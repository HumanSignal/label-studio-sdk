// Offline validator for HumanSignal custom interface modules.
//
// Mirrors the layered checks the Create-Interface modal runs in the browser
// (see services/lse/web/apps/labelstudio/src/pages/Interfaces/interface-utils.ts),
// but offline so it works in CI: the CLI spawns this script with a file path,
// it prints a JSON report on stdout and exits with a non-zero status when
// any error is found.
//
// Layers:
//   1. compile          — sucrase JSX → CJS body
//   2. undefined refs   — regex scan for React.createElement(Foo) where Foo isn't defined
//   3. shape            — last expression is `({default, ...})`, default is a function
//   4. schema           — paramsSchema / inputSchema / outputSchema / regionSchema are
//                         plain objects (not full JSON Schema validation)
//   5–7. module checks  — missing exports, crashes, ScreenRegion contract, outputSchema ↔ parseResults consistency,
//                         annotation round trip, submit-rejected result types and the extended serialization checks,
//                         from the shared generated interface-validation.mjs (FIT-4014): the sandbox runs the same code
//   7a2. static source  — the checks web Save runs, from the same bundle (FIT-4014)
//
// Layer 8 (actual render) is intentionally skipped — that requires React + DOM
// and is covered interactively by the playground.
//
// With `--quality`, the report also carries `quality`: FIT-3587's Screen design-system and contract check
// (`screen-ds-lint.mjs`, bundled from the Interfaces agent's own check). Its contract errors fail validation;
// its style warnings are overridable and never do.

import { readFileSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { transform } from "sucrase";
import { loadHostInterfaceComponentsSync } from "./interface-components-shim.mjs";
import {
  checkUndefinedComponents,
  runExtendedModuleChecks,
  runModuleChecks,
  runStaticSourceChecks,
  withInterfaceComponentsAvailability,
} from "./interface-validation.mjs";

// Stage names `interface validate` reported before FIT-4014 moved these checks to the shared module; kept so existing
// scripts that filter on them keep working. Every other shared check reports its web Save issue code as the stage.
const LEGACY_STATIC_CHECK_STAGES = {
  image_pan_unbounded: "pan-bounds",
  local_state_annotation_persistence: "persistence",
};

// Stage names the module checks reported before FIT-4014; every other shared check reports its issue code.
const LEGACY_MODULE_CHECK_STAGES = {
  missing_get_results: "missing-export",
  missing_parse_results: "missing-export",
  missing_output_schema: "missing-export",
  missing_params_schema: "missing-export",
  get_results_crash: "round-trip",
  parse_results_crash: "round-trip",
  output_schema_parse_results_mismatch: "consistency",
  annotation_round_trip_mismatch: "consistency",
  array_object_result_type: "consistency",
  array_output_serialization: "consistency",
};

const filePath = process.argv[2];
const extraArgs = process.argv.slice(3);
const unknownArgs = extraArgs.filter((arg) => arg !== "--quality");
if (!filePath || !existsSync(filePath) || unknownArgs.length) {
  process.stderr.write(`usage: node validate.mjs <file.jsx> [--quality]\n`);
  process.exit(2);
}

const source = readFileSync(filePath, "utf8");
const report = validate(source, { filePath });
if (extraArgs.includes("--quality")) {
  // `ok` stays the overall verdict; `staticOk` keeps Layers 1–7's own, which gates `--scenario` runs.
  report.staticOk = report.ok;
  report.quality = await checkScreenQuality(source);
  if (!report.quality.ok) report.ok = false;
}
// IMPORTANT: do not call process.exit() here. On non-TTY stdout (i.e. when
// invoked from another process via pipe), `process.stdout.write` is async and
// `process.exit` aborts before the OS pipe drains, truncating the JSON at
// roughly the pipe buffer size (~64 KiB on macOS). Setting `exitCode` lets
// Node finish flushing stdout before it exits naturally.
process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
process.exitCode = report.ok ? 0 : 1;

// ────────────────────────────────────────────────────────────────────────

/**
 * FIT-3587's check, loaded only for `--quality` so plain validation never depends on it. A crash in the check is
 * reported as a warning, not as a contract error, and never costs the caller the rest of the report.
 */
async function checkScreenQuality(source) {
  try {
    const { lintScreenCode } = await import("./screen-ds-lint.mjs");
    const { errors, warnings, hasLegacyEra1Patterns } = lintScreenCode(source);
    return { ok: errors.length === 0, errors, warnings, hasLegacyEra1Patterns };
  } catch (error) {
    report.warnings.push({ stage: "quality", message: `Screen quality check could not run: ${error?.message ?? error}` });
    return { ok: true, skipped: true, errors: [], warnings: [] };
  }
}

function compileScreenBody(source) {
  const { code } = transform(source, {
    transforms: ["jsx"],
    jsxRuntime: "classic",
    production: true,
  });
  const finalExpressionStart = findFinalParenthesizedModuleExpressionStart(code);
  if (finalExpressionStart !== undefined) {
    return `${code.slice(0, finalExpressionStart)}\nreturn ${code.slice(finalExpressionStart)}`;
  }
  return `return (function() { ${code} })()`;
}

function findFinalParenthesizedModuleExpressionStart(jsCode) {
  let expressionEnd = jsCode.length - 1;
  while (expressionEnd >= 0 && (/\s/.test(jsCode[expressionEnd]) || jsCode[expressionEnd] === ";")) {
    expressionEnd -= 1;
  }
  if (expressionEnd < 0 || jsCode[expressionEnd] !== ")") return undefined;

  const expressionStart = findMatchingOpenParen(jsCode, expressionEnd);
  if (expressionStart === undefined) return undefined;

  const innerExpression = jsCode.slice(expressionStart + 1, expressionEnd).trim();
  if (!innerExpression.startsWith("{") || !innerExpression.endsWith("}")) return undefined;

  const prefix = trimTrailingWhitespaceAndComments(jsCode.slice(0, expressionStart));
  if (/\breturn$/.test(prefix)) return undefined;
  if (prefix && !";})]".includes(prefix[prefix.length - 1])) return undefined;

  return expressionStart;
}

function findMatchingOpenParen(jsCode, closeParenIndex) {
  const delimiters = [];
  for (let i = 0; i <= closeParenIndex; i += 1) {
    const ch = jsCode[i];
    const next = jsCode[i + 1];
    if (ch === '"' || ch === "'" || ch === "`") {
      i = skipQuotedToken(jsCode, i, ch);
      continue;
    }
    if (ch === "/" && next === "/") {
      i = skipLineComment(jsCode, i);
      continue;
    }
    if (ch === "/" && next === "*") {
      i = skipBlockComment(jsCode, i);
      continue;
    }
    if (ch === "/" && shouldStartRegex(jsCode, i)) {
      i = skipRegexLiteral(jsCode, i);
      continue;
    }
    if (ch === "(" || ch === "{" || ch === "[") {
      delimiters.push({ char: ch, index: i });
      continue;
    }
    if (ch === ")" || ch === "}" || ch === "]") {
      const opening = delimiters.pop();
      if (!opening || !isMatchingDelimiter(opening.char, ch)) return undefined;
      if (i === closeParenIndex) return opening.char === "(" ? opening.index : undefined;
    }
  }
  return undefined;
}

function skipQuotedToken(jsCode, quoteStartIndex, quote) {
  for (let i = quoteStartIndex + 1; i < jsCode.length; i += 1) {
    if (jsCode[i] === "\\") {
      i += 1;
      continue;
    }
    if (jsCode[i] === quote) return i;
  }
  return jsCode.length - 1;
}

function skipLineComment(jsCode, commentStartIndex) {
  const lineEnd = jsCode.indexOf("\n", commentStartIndex + 2);
  return lineEnd === -1 ? jsCode.length - 1 : lineEnd;
}

function skipBlockComment(jsCode, commentStartIndex) {
  const commentEnd = jsCode.indexOf("*/", commentStartIndex + 2);
  return commentEnd === -1 ? jsCode.length - 1 : commentEnd + 1;
}

function skipRegexLiteral(jsCode, regexStartIndex) {
  let inCharacterClass = false;
  for (let i = regexStartIndex + 1; i < jsCode.length; i += 1) {
    if (jsCode[i] === "\\") {
      i += 1;
      continue;
    }
    if (jsCode[i] === "[") {
      inCharacterClass = true;
      continue;
    }
    if (jsCode[i] === "]") {
      inCharacterClass = false;
      continue;
    }
    if (jsCode[i] === "/" && !inCharacterClass) return i;
  }
  return jsCode.length - 1;
}

function shouldStartRegex(jsCode, slashIndex) {
  for (let i = slashIndex - 1; i >= 0; i -= 1) {
    const ch = jsCode[i];
    if (/\s/.test(ch)) continue;
    const prefixKeyword = jsCode.slice(Math.max(0, i - 32), i + 1).match(/[A-Za-z_$][\w$]*$/)?.[0];
    if (
      prefixKeyword &&
      ["return", "case", "throw", "delete", "void", "typeof", "yield", "await"].includes(prefixKeyword)
    ) {
      return true;
    }
    return "([{=,:;!&|?+-*~^<>".includes(ch);
  }
  return true;
}

function trimTrailingWhitespaceAndComments(value) {
  let trimmed = value.trimEnd();
  while (trimmed) {
    if (trimmed.endsWith("*/")) {
      const commentStart = trimmed.lastIndexOf("/*");
      if (commentStart === -1) return trimmed;
      trimmed = trimmed.slice(0, commentStart).trimEnd();
      continue;
    }
    const lastLineStart = trimmed.lastIndexOf("\n") + 1;
    const lineCommentStart = trimmed.indexOf("//", lastLineStart);
    if (lineCommentStart !== -1) {
      trimmed = trimmed.slice(0, lineCommentStart).trimEnd();
      continue;
    }
    return trimmed;
  }
  return trimmed;
}

function isMatchingDelimiter(opening, closing) {
  return (
    (opening === "(" && closing === ")") ||
    (opening === "{" && closing === "}") ||
    (opening === "[" && closing === "]")
  );
}

function validate(source, options = {}) {
  const errors = [];
  const warnings = [];
  const metadata = {};

  // ── layer 1: compile ────────────────────────────────────────────────
  let body;
  try {
    body = compileScreenBody(source);
  } catch (e) {
    errors.push({ stage: "compile", message: String(e?.message ?? e) });
    return { ok: false, errors, warnings, exports: [], metadata };
  }

  // ── layer 2: undefined component refs ──────────────────────────────
  // Regex scan for `React.createElement(Foo, …)` where `Foo` isn't defined
  // anywhere in the compiled body. Catches typos like `<MyButtn />` that
  // would crash the iframe at render time but pass eval-shape checks.
  // Shared with the sandbox (FIT-4014); the SDK serves window.InterfaceComponents, so destructured bindings count.
  const missingRefs = withInterfaceComponentsAvailability(true, () => checkUndefinedComponents(body));
  if (missingRefs) {
    errors.push({ stage: "undefined-refs", message: missingRefs });
    return { ok: false, errors, warnings, exports: [], metadata, compiled: body };
  }

  // ── layer 3: eval & module shape ────────────────────────────────────
  const React = makeStubReact();
  const EditorUI = makeStubEditorUI();
  const EditorDeps = {};
  const hostComponents = loadHostInterfaceComponentsSync(source) ?? makeStubEditorUI();

  return withNodeBrowserGlobals({ React, EditorUI, EditorDeps, InterfaceComponents: hostComponents }, () => {
    let mod;
    try {
      const factory = new Function(
        "React",
        "useState",
        "useRef",
        "useEffect",
        "useCallback",
        "useMemo",
        "getField",
        "EditorUI",
        "EditorDeps",
        "InterfaceComponents",
        body,
      );
      mod = factory(
        React,
        React.useState,
        React.useRef,
        React.useEffect,
        React.useCallback,
        React.useMemo,
        getField,
        EditorUI,
        EditorDeps,
        hostComponents,
      );
    } catch (e) {
      errors.push({ stage: "eval", message: String(e?.message ?? e) });
      return { ok: false, errors, warnings, exports: [], metadata };
    }

    if (!mod || typeof mod !== "object") {
      errors.push({
        stage: "shape",
        message: "Module did not return an object — last expression must be `({ default: Component, ... })`",
      });
      return { ok: false, errors, warnings, exports: [], metadata };
    }
    if (typeof mod.default !== "function") {
      errors.push({ stage: "shape", message: "Module is missing `default` export (must be a function component)" });
    }

    const exports_ = Object.keys(mod);
    metadata.hasDefault = typeof mod.default === "function";
    metadata.hasGetResults = typeof mod.getResults === "function";
    metadata.hasParseResults = typeof mod.parseResults === "function";
    metadata.hasParamsSchema = isPlainObject(mod.paramsSchema);
    metadata.hasInputSchema = isPlainObject(mod.inputSchema);
    metadata.hasOutputSchema = isPlainObject(mod.outputSchema);
    metadata.hasRegionSchema = isPlainObject(mod.regionSchema);
    metadata.specVersion = typeof mod.specVersion === "number" ? mod.specVersion : null;
    if (metadata.hasParamsSchema) metadata.paramsSchema = mod.paramsSchema;
    if (metadata.hasInputSchema) metadata.inputSchema = mod.inputSchema;
    if (metadata.hasOutputSchema) metadata.outputSchema = mod.outputSchema;
    if (metadata.hasRegionSchema) metadata.regionSchema = mod.regionSchema;

    // ── layer 4: schema sanity ──────────────────────────────────────────
    for (const key of ["paramsSchema", "inputSchema", "outputSchema", "regionSchema"]) {
      if (mod[key] !== undefined && !isPlainObject(mod[key])) {
        errors.push({ stage: "schema", message: `\`${key}\` must be a plain object if present` });
      }
    }
    for (const message of validateDataFieldOptionalContract(mod)) {
      errors.push({ stage: "schema", message });
    }

    // ── layers 5–7: module checks, shared with Save, Preview and the Interfaces agent (FIT-4014) ──
    // Missing exports, getResults / parseResults crashes, the ScreenRegion contract, the outputSchema ↔ parseResults
    // consistency, the annotation round trip and the result types a real submit rejects (runModuleChecks), then the
    // extended serialization checks the sandbox runs on the raw module (runExtendedModuleChecks). Same code, codes and
    // severities as the sandbox; `interface-validation.mjs` is generated from @humansignal/interface-contract.
    const moduleIssues = [
      ...runModuleChecks(mod, { jsxSource: source, interfaceComponentsAvailable: true }),
      ...runExtendedModuleChecks(mod, source, { interfaceComponentsAvailable: true }),
    ];
    for (const issue of moduleIssues) {
      const entry = { stage: LEGACY_MODULE_CHECK_STAGES[issue.code] ?? issue.code, code: issue.code, message: issue.message };
      (issue.severity === "error" ? errors : warnings).push(entry);
    }

    // ── layer 7a2: static source checks, shared with web Save (FIT-4014) ──
    // `interface-validation.mjs` is generated from the same module Save runs (build-interface-validation.mjs), so
    // both report the same issues with the same severities.
    for (const issue of runStaticSourceChecks(source, { outputSchema: metadata.hasOutputSchema ? mod.outputSchema : undefined })) {
      // `code` is the issue code web Save reports for the same check (FIT-4014); `stage` keeps the pre-FIT-4014 name.
      const entry = { stage: LEGACY_STATIC_CHECK_STAGES[issue.code] ?? issue.code, code: issue.code, message: issue.message };
      (issue.severity === "error" ? errors : warnings).push(entry);
    }

    // ── layer 7b: sibling task.json schema & envelope sanity ─────────────
    if (options.filePath) {
      const taskCheck = validateSiblingTaskJson(mod, options.filePath);
      if (taskCheck?.error) {
        errors.push({ stage: "task-data", message: taskCheck.error });
      }
      if (taskCheck?.warning) {
        warnings.push({ stage: "task-data", message: taskCheck.warning });
      }
    }

    return {
      ok: errors.length === 0,
      errors,
      warnings,
      exports: exports_,
      metadata,
      // Pass the compiled body through so callers (push) don't need a second
      // sucrase invocation. Always present on a successful compile, even when
      // shape/schema/round-trip layers report errors.
      compiled: body,
    };
  });
}

// ── helpers ─────────────────────────────────────────────────────────────

function createMemoryStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(String(k)) ? store.get(String(k)) : null),
    setItem: (k, v) => {
      store.set(String(k), String(v));
    },
    removeItem: (k) => {
      store.delete(String(k));
    },
    clear: () => {
      store.clear();
    },
  };
}

function makeStubEditorUI(prefix = "EditorUI") {
  const fn = () => null;
  const cache = new Map();
  return new Proxy(fn, {
    get(target, prop, receiver) {
      if (typeof prop !== "string") return Reflect.get(target, prop, receiver);
      if (prop in target) return Reflect.get(target, prop, receiver);
      if (!cache.has(prop)) {
        cache.set(prop, makeStubEditorUI(`${prefix}.${prop}`));
      }
      return cache.get(prop);
    },
  });
}

function withNodeBrowserGlobals(globals, fn) {
  const hadWindow = Object.prototype.hasOwnProperty.call(globalThis, "window");
  const prevWindow = globalThis.window;
  const hadIC = Object.prototype.hasOwnProperty.call(globalThis, "InterfaceComponents");
  const prevIC = globalThis.InterfaceComponents;

  const win = hadWindow && prevWindow && typeof prevWindow === "object" ? prevWindow : {
    location: {
      href: "http://localhost/",
      origin: "http://localhost",
      protocol: "http:",
      host: "localhost",
      hostname: "localhost",
      port: "",
      pathname: "/",
      search: "",
      hash: "",
    },
    localStorage: createMemoryStorage(),
    sessionStorage: createMemoryStorage(),
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {
      return true;
    },
    postMessage() {},
    matchMedia: () => ({
      matches: false,
      media: "",
      addEventListener() {},
      removeEventListener() {},
    }),
  };

  const prevWinProps = new Map();
  for (const [k, v] of Object.entries(globals)) {
    prevWinProps.set(k, { had: Object.prototype.hasOwnProperty.call(win, k), val: win[k] });
    win[k] = v;
  }

  globalThis.window = win;
  globalThis.InterfaceComponents = globals.InterfaceComponents;

  try {
    return fn();
  } finally {
    for (const [k, info] of prevWinProps.entries()) {
      if (info.had) win[k] = info.val;
      else delete win[k];
    }
    if (hadWindow) globalThis.window = prevWindow;
    else delete globalThis.window;
    if (hadIC) globalThis.InterfaceComponents = prevIC;
    else delete globalThis.InterfaceComponents;
  }
}

function makeStubReact() {
  // Components aren't invoked during validate — only the module's last-expression
  // object literal is evaluated. So the stub only needs to satisfy code that
  // *might* run at module top level (rare).
  const noop = () => null;
  const factory = (..._args) => null;
  factory.createElement = factory;
  factory.Fragment = "Fragment";
  factory.useState = (init) => [typeof init === "function" ? init() : init, noop];
  factory.useReducer = (_reducer, init) => [init, noop];
  factory.useRef = (val) => ({ current: val });
  factory.useEffect = noop;
  factory.useLayoutEffect = noop;
  factory.useCallback = (fn) => fn;
  factory.useMemo = (fn) => (typeof fn === "function" ? fn() : fn);
  factory.useId = () => "id";
  factory.createContext = (def) => ({ Provider: noop, Consumer: noop, _currentValue: def });
  factory.useContext = (ctx) => ctx?._currentValue;
  factory.forwardRef = (fn) => fn;
  factory.memo = (fn) => fn;
  return factory;
}

function extractDataFieldPaths(raw) {
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed ? [trimmed] : [];
  }
  if (Array.isArray(raw)) {
    return raw
      .filter((item) => typeof item === "string" && item.trim().length > 0)
      .map((item) => item.trim());
  }
  return [];
}

function validateDataFieldOptionalContract(mod) {
  const messages = [];
  const inputProps = isPlainObject(mod.inputSchema?.properties) ? mod.inputSchema.properties : {};
  const paramsProps = isPlainObject(mod.paramsSchema?.properties) ? mod.paramsSchema.properties : {};

  for (const [key, def] of Object.entries(paramsProps)) {
    if (!isPlainObject(def)) continue;
    const isDataField = def.type === "dataField" || /Field$/i.test(key);
    if (!isDataField) continue;
    if (def.required === false) {
      messages.push(
        `paramsSchema.${key} uses \`required: false\`, which import validation ignores — declare optional dataFields with \`optional: true\` on inputSchema.${key} instead.`,
      );
    }
    const inputDef = inputProps[key];
    if (def.optional === true && isPlainObject(inputDef) && inputDef.type === "dataField" && inputDef.optional !== true) {
      messages.push(
        `paramsSchema.${key} sets \`optional: true\`, but inputSchema.${key} does not — import validation reads \`optional: true\` from inputSchema only. Set \`optional: true\` on inputSchema.${key}.`,
      );
    }
  }

  for (const [key, def] of Object.entries(inputProps)) {
    if (!isPlainObject(def) || def.type !== "dataField") continue;
    if (def.required === false) {
      messages.push(
        `inputSchema.${key} uses \`required: false\`, which import validation ignores — declare optional dataFields with \`optional: true\` instead.`,
      );
    }
  }

  return messages;
}

function collectDeclaredTaskDataFields(mod) {
  const fields = [];
  const seenPaths = new Set();
  const inputSchema = isPlainObject(mod.inputSchema) ? mod.inputSchema : null;
  const paramsSchema = isPlainObject(mod.paramsSchema) ? mod.paramsSchema : null;
  const inputProps = inputSchema && isPlainObject(inputSchema.properties) ? inputSchema.properties : {};
  const inputRequiredSet = new Set(Array.isArray(inputSchema?.required) ? inputSchema.required : []);

  // inputSchema is authoritative for dataField optionality and dataType (mirrors backend import
  // validation and playground-core listDataFieldMappings). Only `optional: true` marks a field optional.
  for (const [key, def] of Object.entries(inputProps)) {
    if (!isPlainObject(def) || def.type !== "dataField") continue;
    const resolvedPaths = extractDataFieldPaths(def.default);
    const effectivePaths =
      resolvedPaths.length > 0 ? resolvedPaths : def.default === undefined && inputRequiredSet.has(key) ? [key] : [];
    const dataType = typeof def.dataType === "string" ? def.dataType.toLowerCase() : null;
    for (const taskPath of effectivePaths) {
      if (seenPaths.has(taskPath)) continue;
      seenPaths.add(taskPath);
      const requiredGroup =
        typeof def.requiredGroup === "string" && def.requiredGroup.trim() ? def.requiredGroup.trim() : null;
      fields.push({ taskPath, dataType, optional: def.optional === true, requiredGroup });
    }
  }

  // Fallback to paramsSchema dataFields only for keys/paths not already declared in inputSchema.
  if (paramsSchema && isPlainObject(paramsSchema.properties)) {
    const paramsRequiredSet = new Set(Array.isArray(paramsSchema.required) ? paramsSchema.required : []);
    for (const [key, def] of Object.entries(paramsSchema.properties)) {
      if (!isPlainObject(def) || def.type !== "dataField") continue;
      if (key in inputProps) continue;
      const resolvedPaths = extractDataFieldPaths(def.default);
      const effectivePaths =
        resolvedPaths.length > 0
          ? resolvedPaths
          : def.default === undefined && paramsRequiredSet.has(key)
            ? [key]
            : [];
      const dataType = typeof def.dataType === "string" ? def.dataType.toLowerCase() : null;
      for (const taskPath of effectivePaths) {
        if (seenPaths.has(taskPath)) continue;
        seenPaths.add(taskPath);
        fields.push({ taskPath, dataType, optional: def.optional === true });
      }
    }
  }

  return fields;
}

function collectRequiredTaskPaths(mod) {
  const paths = new Set();
  for (const field of collectDeclaredTaskDataFields(mod)) {
    if (!field.optional) paths.add(field.taskPath);
  }

  // Standard JSON Schema (non-dataField) required properties on inputSchema
  // (mirrors backend _standard_input_schema_subset).
  const inputSchema = isPlainObject(mod.inputSchema) ? mod.inputSchema : null;
  if (inputSchema) {
    const props = isPlainObject(inputSchema.properties) ? inputSchema.properties : {};
    const requiredSet = new Set(Array.isArray(inputSchema.required) ? inputSchema.required : []);
    for (const reqKey of requiredSet) {
      if (typeof reqKey !== "string" || !reqKey.trim()) continue;
      const def = props[reqKey];
      if (isPlainObject(def) && def.type === "dataField") continue;
      paths.add(reqKey.trim());
    }
  }

  return [...paths];
}

// A task must fill at least one dataField of each inputSchema `requiredGroup` (alternative inputs such as
// Document OCR's `pdf` or `pages`). Null, blank text and empty lists/objects do not count. Mirrors backend
// validate_task_data_against_input_schema and playground-core findUnmetRequiredGroups (FIT-3996).
function hasTaskDataValue(value) {
  if (value === undefined || value === null) return false;
  if (typeof value === "string") return value.trim().length > 0;
  if (Array.isArray(value)) return value.length > 0;
  if (isPlainObject(value)) return Object.keys(value).length > 0;
  return true;
}

function collectUnmetRequiredGroups(mod, data) {
  const groups = new Map();
  for (const field of collectDeclaredTaskDataFields(mod)) {
    if (!field.requiredGroup) continue;
    const paths = groups.get(field.requiredGroup) ?? [];
    paths.push(field.taskPath);
    groups.set(field.requiredGroup, paths);
  }
  return [...groups.values()]
    .filter((paths) => !paths.some((p) => hasTaskDataValue(getField(data, p))))
    .map((paths) => [...paths].sort());
}

function isInlineTimeSeriesValue(value) {
  if (!isPlainObject(value)) return false;
  const columns = Object.values(value);
  if (columns.length < 2) return false;
  if (!columns.every((col) => Array.isArray(col) && col.length >= 2)) return false;
  const len = columns[0].length;
  return columns.every((col) => col.length === len && col.every((n) => typeof n === "number" && Number.isFinite(n)));
}

function taskValueMatchesDeclaredDataType(value, expectedType) {
  if (!expectedType) return true;
  if (expectedType === "string") return typeof value === "string" || isInlineTimeSeriesValue(value);
  if (expectedType === "number" || expectedType === "integer") return typeof value === "number" && Number.isFinite(value);
  if (expectedType === "array") return Array.isArray(value);
  if (expectedType === "object") return isPlainObject(value);
  // Unknown types pass (mirrors backend _check_type).
  return true;
}

function validateSiblingTaskJson(mod, jsxPath) {
  const taskPath = join(dirname(jsxPath), "task.json");
  if (!existsSync(taskPath)) return null;
  let parsed;
  try {
    parsed = JSON.parse(readFileSync(taskPath, "utf8"));
  } catch (e) {
    return { error: `Invalid task.json (${e?.message ?? e}).` };
  }
  if (!isPlainObject(parsed)) {
    return {
      error:
        'task.json must be a JSON object representing raw task.data (not an array or primitive), never wrapped in { "data": ... }.',
    };
  }
  const requiredPaths = collectRequiredTaskPaths(mod);
  const missingPaths = requiredPaths.filter((p) => getField(parsed, p) === undefined);
  // `interface pull` writes `{}` when the saved interface has no `data_sample`;
  // warn rather than blocking `validate` / `sync` on an unpopulated sample.
  if (Object.keys(parsed).length === 0) {
    if (missingPaths.length > 0) {
      return {
        warning: `task.json is empty ({}); missing sample values for required task paths: ${missingPaths.join(", ")}.`,
      };
    }
    // Templates whose inputs are all alternatives (requiredGroup) have no required path, but still need one.
    const emptyUnmetGroups = collectUnmetRequiredGroups(mod, parsed);
    if (emptyUnmetGroups.length > 0) {
      return {
        warning: `task.json is empty ({}); missing a sample value for at least one of the task paths ${emptyUnmetGroups
          .map((paths) => paths.join(" or "))
          .join("; and one of ")}.`,
      };
    }
    return null;
  }
  const wrapped = isPlainObject(parsed.data) ? parsed.data : null;
  const isSingleDataEnvelope = wrapped && Object.keys(parsed).length === 1;
  if (
    wrapped &&
    ((missingPaths.length > 0 && requiredPaths.every((p) => getField(wrapped, p) !== undefined)) ||
      (missingPaths.length > 0 && missingPaths.some((p) => getField(wrapped, p) !== undefined)) ||
      isSingleDataEnvelope)
  ) {
    const sampleKeys = (requiredPaths.length > 0 ? requiredPaths : Object.keys(wrapped)).slice(0, 4);
    const keyHint = sampleKeys.length ? ` (top-level keys like ${sampleKeys.map((k) => `'${k}'`).join(", ")})` : "";
    return { error: `task.json must be the raw task.data object${keyHint}, not wrapped in { "data": ... }.` };
  }
  if (missingPaths.length > 0) {
    return {
      error: `task.json is missing required task paths: ${missingPaths.join(", ")}. Put each dataField default path at the top level of task.json.`,
    };
  }
  const unmetGroups = collectUnmetRequiredGroups(mod, parsed);
  if (unmetGroups.length > 0) {
    return {
      error: `task.json needs a value in at least one of the task paths ${unmetGroups
        .map((paths) => paths.join(" or "))
        .join("; and one of ")} (dataFields sharing a requiredGroup).`,
    };
  }
  const typeErrors = [];
  for (const field of collectDeclaredTaskDataFields(mod)) {
    const value = getField(parsed, field.taskPath);
    if (value === undefined || value === null) continue;
    if (!taskValueMatchesDeclaredDataType(value, field.dataType)) {
      typeErrors.push(
        `Field "${field.taskPath}" has type "${describe(value)}" but expected "${field.dataType}"`,
      );
    }
  }
  if (typeErrors.length > 0) {
    return { error: `task.json has invalid field types: ${typeErrors.join("; ")}.` };
  }
  return null;
}

function getField(obj, path) {
  if (!obj || typeof obj !== "object" || !path) return undefined;
  if (Object.prototype.hasOwnProperty.call(obj, path)) return obj[path];
  return path.split(".").reduce((o, k) => (o && typeof o === "object" ? o[k] : undefined), obj);
}

function isPlainObject(v) {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function describe(v) {
  if (v === null) return "null";
  if (Array.isArray(v)) return "array";
  return typeof v;
}

