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
//   5. missing exports  — warn for missing getResults / parseResults / outputSchema / paramsSchema
//   6. round-trip       — getResults/parseResults run without throwing on stub input
//   7. consistency      — outputSchema → mock LLM → parseResults round-trip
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

const SAME_RESULT_OBJECT_UNIT = String.raw`(?:(?!from_name\s*:)(?:\{(?:[^{}]|\{[^{}]*\})*\}|[^{}]))`;
const RESULT_TYPE_LITERAL = String.raw`\btype\s*:\s*["']([^"']+)["']`;
const PAN_CLAMP_HELPER_RE =
  /\b(?:clamp|bound|constrain|limit)(?:Image)?(?:Pan|PanOffset|PanPos|PanPosition|PanXY|Offset|Translate|Translation|View|ViewPan|Viewport|ViewportPan|Axis)\s*\(/i;
const GENERIC_CLAMP_CALL_RE = /\bclamp\s*\(/;
const DEDICATED_PAN_SETTER_RE =
  /\bset(?:Image|Canvas|View|Viewport)?Pan(?:Offset|Pos|Position|XY|X|Y)?\s*\(/g;
const GENERIC_VIEW_SETTER_RE =
  /\bset(?:View|ViewState|Transform|Offset|Translate|Translation)\s*\(/g;
const PAN_DELTA_TOKEN_RE =
  /\b(?:clientX|clientY|movementX|movementY|pageX|pageY|dx|dy|deltaX|deltaY|originX|originY|startX|startY|lastX|lastY)\b/;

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
  const missingRefs = checkUndefinedComponents(body);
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

    // ── layer 5: missing optional exports (warnings) ────────────────────
    // Mirrors the in-app modal — these are ergonomic warnings, not blocking
    // errors. They flag interfaces that will work but lose some capability.
    if (!metadata.hasGetResults) {
      warnings.push({
        stage: "missing-export",
        message:
          "Missing `getResults` — the shell's default serialization will be used, which may not match your annotation structure",
      });
    }
    if (!metadata.hasParseResults) {
      warnings.push({
        stage: "missing-export",
        message: "Missing `parseResults` — saved annotations may not load back correctly",
      });
    }
    if (!metadata.hasOutputSchema) {
      warnings.push({
        stage: "missing-export",
        message: "Missing `outputSchema` — auto-labeling (Prompter) will not work with this interface",
      });
    }
    if (!metadata.hasParamsSchema) {
      warnings.push({
        stage: "missing-export",
        message: "Missing `paramsSchema` — the interface won't be configurable per-project",
      });
    }

    // ── layer 6: serialization round-trip ───────────────────────────────

    if (metadata.hasGetResults) {
      runSafe(() => mod.getResults([], []), (err) =>
        errors.push({ stage: "round-trip", message: `getResults([]) threw: ${err.message}` }),
      );
      runSafe(
        () => {
          const out = mod.getResults(seedRegions(), []);
          if (!Array.isArray(out)) {
            errors.push({
              stage: "round-trip",
              message: `getResults must return an array of AnnotationResult objects (got ${describe(out)})`,
            });
          }
          return out;
        },
        (err) => errors.push({ stage: "round-trip", message: `getResults(seed) threw: ${err.message}` }),
      );
    }

    if (metadata.hasParseResults) {
      runSafe(() => mod.parseResults([]), (err) =>
        errors.push({ stage: "round-trip", message: `parseResults([]) threw: ${err.message}` }),
      );
    }

    if (metadata.hasGetResults && metadata.hasParseResults) {
      runSafe(
        () => {
          const seeded = seedRegions();
          const serialized = mod.getResults(seeded, []);
          if (!Array.isArray(serialized)) return;
          const parsed = mod.parseResults(serialized);
          if (!parsed || !Array.isArray(parsed.regions)) {
            errors.push({
              stage: "round-trip",
              message: `parseResults must return \`{ regions: [...] }\` (got ${describe(parsed)})`,
            });
          }
        },
        (err) => errors.push({ stage: "round-trip", message: `Round-trip threw: ${err.message}` }),
      );
    }

    // ── layer 7: outputSchema ↔ parseResults consistency ────────────────
    // Generates a mock LLM JSON response from outputSchema, converts it to LS
    // annotation results (same mapping the Prompter pipeline uses), and feeds
    // that into parseResults. Catches deserializers that work for hand-built
    // results but not for ones produced by the Prompter.
    const observed = {};
    const consistency = validateOutputSchemaConsistency(mod, source, observed);
    if (!consistency.ok && consistency.error) {
      errors.push({ stage: "consistency", message: consistency.error });
    }

    // ── layer 7a: result types the server rejects on array-of-object fields ──
    for (const message of validateArrayOfObjectResultTypes(mod, source, observed.results)) {
      errors.push({ stage: "consistency", message });
    }

    // ── layer 7a2: hand-rolled image panning must stay bounded inside canvas ──
    const panBounds = validateImagePanBounds(source);
    if (!panBounds.ok && panBounds.error) {
      errors.push({ stage: "pan-bounds", message: panBounds.error });
    }

    // ── layer 7a3: annotation state must reach the editor shell (port of interface-utils.ts) ──
    const persistence = validatePersistentAnnotationState(source, { hasOutputSchema: metadata.hasOutputSchema });
    if (!persistence.ok && persistence.error) {
      errors.push({ stage: "persistence", message: persistence.error });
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

// ── undefined component refs (port of interface-utils.ts:checkUndefinedComponents)
function checkUndefinedComponents(compiledBody) {
  const referenced = new Set();
  const createRe = /React\.createElement\(([A-Z][A-Za-z0-9_]*)\s*[,)]/g;
  let m;
  while ((m = createRe.exec(compiledBody)) !== null) {
    referenced.add(m[1]);
  }
  if (referenced.size === 0) return null;
  const defined = new Set(["React"]);
  const defRe = /(?:function|const|let|var|class)\s+([A-Z][A-Za-z0-9_]*)/g;
  while ((m = defRe.exec(compiledBody)) !== null) {
    defined.add(m[1]);
  }
  // Destructured PascalCase bindings: `const { ImageCanvas, AnswerForm: Form, Foo = Bar } = window.InterfaceComponents`
  const destructureRe = /(?:const|let|var)\s*\{([^}]+)\}\s*=/g;
  while ((m = destructureRe.exec(compiledBody)) !== null) {
    for (const entry of m[1].split(",")) {
      const lhs = entry.split("=")[0].trim();
      if (!lhs || lhs.startsWith("...")) continue;
      const colonIdx = lhs.indexOf(":");
      const local = (colonIdx >= 0 ? lhs.slice(colonIdx + 1) : lhs).trim();
      if (/^[A-Z][A-Za-z0-9_]*$/.test(local)) {
        defined.add(local);
      }
    }
  }
  const missing = [];
  for (const name of referenced) {
    if (!defined.has(name)) missing.push(name);
  }
  if (missing.length === 0) return null;
  const subject = missing.length > 1 ? "These are" : "This is";
  const plural = missing.length > 1 ? "s" : "";
  return `Undefined component${plural}: ${missing.join(", ")}. ${subject} referenced in JSX but not defined anywhere in the code.`;
}

// ── outputSchema → mock LLM → annotation results → parseResults round-trip
// (port of interface-utils.ts:generateMockLlmOutput / outputToLsRegions /
// validateOutputSchemaConsistency)

/**
 * Leave out of a mock a dependsOn follow-up its parent's mock value doesn't ask: the parent is not in the mock, or
 * its value (a choice, the one item of a label array, a number, a boolean as "True"/"False") is not one of the follow-up's triggers. The server
 * refuses an answer to a question that is not asked. A trigger that can't be compared (a label key that is not one of
 * the parent's options) keeps the follow-up.
 */
function withoutUnaskedFollowUps(properties, mock) {
  const integer = /^(0|-?[1-9][0-9]*)$/;
  const token = (value) => (typeof value === "boolean" ? (value ? "True" : "False") : String(value));
  let changed = true;
  while (changed) {
    changed = false;
    for (const key of Object.keys(mock)) {
      const dep = properties[key]?.dependsOn;
      if (!dep || typeof dep !== "object" || typeof dep.field !== "string") continue;
      if (!(dep.field in mock)) {
        delete mock[key];
        changed = true;
        continue;
      }
      if (dep.any === true) continue;
      const keys = (Array.isArray(dep.paramKey) ? dep.paramKey : [dep.paramKey]).map(token);
      const parentValue = mock[dep.field];
      const parentDef = properties[dep.field] ?? {};
      const options = Array.isArray(parentDef.enum) ? parentDef.enum : parentDef.items?.enum;
      const picked = Array.isArray(parentValue) ? parentValue.map(token) : [token(parentValue)];
      const comparable =
        typeof parentValue === "number"
          ? keys.every((k) => integer.test(k))
          : typeof parentValue === "boolean"
            ? keys.every((k) => k === "True" || k === "False")
            : Array.isArray(options) && keys.every((k) => options.map(token).includes(k));
      if (comparable && !picked.some((value) => keys.includes(value))) {
        delete mock[key];
        changed = true;
      }
    }
  }
  return mock;
}

function generateMockLlmOutput(outputSchema) {
  const properties = outputSchema?.properties;
  if (!properties) return {};
  const mock = {};
  for (const [key, def] of Object.entries(properties)) {
    if (!def || typeof def !== "object") continue;
    let fieldType = def.type ?? "string";
    if (Array.isArray(fieldType)) fieldType = fieldType.find((t) => t !== "null") ?? "string";
    if (fieldType === "object") continue;
    if (def.$param && (!Array.isArray(def.enum) || def.enum.length === 0)) continue;
    const lsType = def["x-ls-type"];
    if (fieldType === "string" && Array.isArray(def.enum) && def.enum.length > 0) {
      mock[key] = def.enum[0];
    } else if (fieldType === "string") {
      mock[key] = lsType === "datetime" ? "2024-01-31" : "sample text";
    } else if (fieldType === "number" || fieldType === "integer") {
      mock[key] = lsType === "rating" ? 1 : 0;
    } else if (fieldType === "boolean") {
      mock[key] = true;
    } else if (fieldType === "array") {
      const items = def.items;
      if (items?.type === "object") continue;
      if (items?.$param && (!Array.isArray(items.enum) || items.enum.length === 0)) continue;
      mock[key] = Array.isArray(items?.enum) && items.enum.length > 0 ? [items.enum[0]] : ["sample"];
    } else {
      mock[key] = "sample text";
    }
  }
  return withoutUnaskedFollowUps(properties, mock);
}

function inferCandidateToNames(mod, source) {
  const names = new Set();
  const inputProps = mod?.inputSchema?.properties;
  if (inputProps && typeof inputProps === "object") {
    for (const key of Object.keys(inputProps)) names.add(key);
  }
  const paramProps = mod?.paramsSchema?.properties;
  if (paramProps && typeof paramProps === "object") {
    for (const [key, def] of Object.entries(paramProps)) {
      if (/(?:field|toname)$/i.test(key) && typeof def?.default === "string" && def.default.trim()) {
        names.add(def.default.trim());
      }
    }
  }
  if (typeof source === "string") {
    for (const re of [
      /\bto_name\s*:\s*["']([^"']+)["']/g,
      /\btoName\s*[:=]\s*["']([^"']+)["']/g,
      /\bTO_NAME\s*=\s*["']([^"']+)["']/g,
    ]) {
      let m;
      while ((m = re.exec(source)) !== null) {
        if (m[1]) names.add(m[1]);
      }
    }
  }
  names.add("data");
  return [...names];
}

function buildArrayCandidateRegions(fieldKey, labels, toNames = ["data"], options = {}) {
  const normalizedLabels = (Array.isArray(labels) ? labels : [labels]).map(String);
  const targetNames = toNames.length > 0 ? toNames : ["data"];
  const hasItemsEnum = options.hasItemsEnum !== false;
  const candidates = [];
  for (const toName of targetNames) {
    if (!hasItemsEnum) {
      candidates.push({
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "labels",
        value: normalizedLabels,
      });
    }
    candidates.push(
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "choices",
        value: { choices: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "labels",
        value: { start: 0, end: 5, channel: 0, labels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "rectanglelabels",
        value: { x: 10, y: 20, width: 30, height: 40, rotation: 0, rectanglelabels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "labels",
        value: { x: 0, y: 0, z: 0, l: 4.2, w: 1.9, h: 1.6, yaw: 0, pitch: 0, roll: 0, labels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "labels",
        value: { start: 0, end: 6, text: "sample", labels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "timeserieslabels",
        value: { start: 0, end: 10, instant: false, timeserieslabels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "timelinelabels",
        value: { ranges: [{ start: 1, end: 5 }], timelinelabels: normalizedLabels },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "taxonomy",
        value: { taxonomy: [normalizedLabels] },
      },
      {
        id: `mock-${fieldKey}`,
        from_name: fieldKey,
        to_name: toName,
        type: "ranker",
        value: { ranker: { default: normalizedLabels } },
      },
    );
  }
  return candidates;
}

function escapeRegExp(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function collectStringConstants(source) {
  const constants = new Map();
  const pattern = /\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*["']([^"']+)["']\s*;?/g;
  let match;
  while ((match = pattern.exec(source || "")) !== null) {
    constants.set(match[1], match[2]);
  }
  return constants;
}

function resolveKeyExpression(expression, constants) {
  const keys = [];
  const literalPattern = /["']([^"']+)["']/g;
  let literalMatch;
  while ((literalMatch = literalPattern.exec(expression || "")) !== null) {
    keys.push(literalMatch[1]);
  }
  const withoutLiterals = (expression || "").replace(/["'][^"']*["']/g, "");
  const identifierPattern = /(?<![.\w$])([A-Za-z_$][\w$]*)/g;
  let identifierMatch;
  while ((identifierMatch = identifierPattern.exec(withoutLiterals)) !== null) {
    const resolved = constants.get(identifierMatch[1]);
    if (resolved !== undefined) keys.push(resolved);
  }
  return keys;
}

function isSpatialAnnotationResultType(resultType) {
  return (
    /^(?:rectanglelabels|keypointlabels|polygonlabels|brushlabels|ellipselabels|videovectorlabels)$/.test(resultType) ||
    (typeof resultType === "string" && resultType.endsWith("labels") && resultType !== "labels")
  );
}

function getResultsTypeOccurrencesForField(fieldKey, source) {
  if (!fieldKey || !source) return [];
  const fromName = String.raw`from_name\s*:\s*(?:[^\n,]{0,80}\|\|\s*)?["']${escapeRegExp(fieldKey)}["']`;
  const unit = SAME_RESULT_OBJECT_UNIT;
  const found = new Map();
  const fromNameFirst = new RegExp(`${fromName}${unit}{0,400}?${RESULT_TYPE_LITERAL}`, "gi");
  for (const match of source.matchAll(fromNameFirst)) {
    if (!found.has(match.index)) found.set(match.index, match[1]);
  }
  const typeFirst = new RegExp(`${RESULT_TYPE_LITERAL}${unit}{0,400}?${fromName}`, "gi");
  for (const match of source.matchAll(typeFirst)) {
    const fromNameIndex = match.index + match[0].search(/from_name\s*:/i);
    if (!found.has(fromNameIndex)) found.set(fromNameIndex, match[1]);
  }
  return [...found.entries()].sort(([a], [b]) => a - b).map(([fromNameIndex, type]) => ({ fromNameIndex, type }));
}

function getResultsOccurrenceForField(fieldKey, source) {
  const occurrences = getResultsTypeOccurrencesForField(fieldKey, source);
  return occurrences.find(({ type }) => isSpatialAnnotationResultType(type)) ?? occurrences[0] ?? null;
}

function getResultsResultTypeForField(fieldKey, source) {
  return getResultsOccurrenceForField(fieldKey, source)?.type ?? null;
}

function isNonSpatialChoiceBinding(fieldKey, source) {
  if (!source) return false;
  const constants = collectStringConstants(source);
  const jsxChoicePattern = /<ChoiceGroup\b[^>]*\bfromName\s*=\s*\{?\s*([^,\s>}]+)/g;
  for (const match of source.matchAll(jsxChoicePattern)) {
    if (resolveKeyExpression(match[1], constants).includes(fieldKey)) return true;
  }
  const helperChoicePattern = /(?:toChoicesResult|fromChoicesResult)\s*\([^)]*\bfromName\s*:\s*([^,\n}]+)/g;
  for (const match of source.matchAll(helperChoicePattern)) {
    if (resolveKeyExpression(match[1], constants).includes(fieldKey)) return true;
  }
  const answerFieldPattern =
    /\bname\s*:\s*([^,\n}]+),\s*(?:type|kind)\s*:\s*["'](?:choices|taxonomy|textarea|rating|number|datetime|pairwise|ranker)["']/g;
  for (const match of source.matchAll(answerFieldPattern)) {
    if (resolveKeyExpression(match[1], constants).includes(fieldKey)) return true;
  }
  if (
    /\b(?:AnswerForm|answersToResults)\b/.test(source) &&
    new RegExp(`\\bname\\s*:\\s*["']${escapeRegExp(fieldKey)}["']`).test(source)
  ) {
    return true;
  }
  return false;
}

function componentBindsFromName(source, componentPattern, fieldKey, constants) {
  const pattern = new RegExp(`(?:${componentPattern})[\\s\\S]{0,600}?\\bfromName\\s*[:=]\\s*([^,\\n}>]+)`, "g");
  for (const match of source.matchAll(pattern)) {
    if (resolveKeyExpression(match[1], constants).includes(fieldKey)) return true;
  }
  return false;
}

function textSpanOutputFieldKey(outputSchema) {
  const properties = outputSchema?.properties;
  if (!properties || typeof properties !== "object") return null;
  for (const [key, definition] of Object.entries(properties)) {
    const def = definition || {};
    const searchable = `${key} ${def.title || ""} ${def.description || ""}`;
    if (
      /\b(?:ner|entit(?:y|ies)|span|spans|evidence|highlight|highlights|audio|time[- ]?span|waveform|speaker)\b/i.test(
        searchable,
      ) &&
      def.type !== "object"
    ) {
      return key;
    }
  }
  return null;
}

function isComponentCanvasArrayField(fieldKey, source, outputSchema, options) {
  if (!source || !options.usesComponent(source)) return false;
  const fieldDef = outputSchema?.properties?.[fieldKey];
  if (fieldDef?.["x-ls-type"] === "choices") return false;
  const resultType = getResultsResultTypeForField(fieldKey, source);
  if (resultType === "choices" || resultType === "number" || resultType === "textarea") return false;
  if (isNonSpatialChoiceBinding(fieldKey, source)) return false;
  const constants = collectStringConstants(source);
  if (componentBindsFromName(source, options.componentPattern, fieldKey, constants)) return true;
  if (!/\b(?:AnswerForm|ChoiceGroup|TextCanvas|answersToResults|toChoicesResult)\b/.test(source)) {
    return true;
  }
  if (options.allowTextSpanFallback && !/\bTextCanvas\b/.test(source) && textSpanOutputFieldKey(outputSchema) === fieldKey) {
    return true;
  }
  return fieldKey === options.defaultFromName;
}

function usesAudioCanvasResults(source) {
  return /\b(?:AudioCanvas|toAudioResults|fromAudioResults)\b/.test(source || "");
}

function usesImageCanvasResults(source) {
  return /\b(?:ImageCanvas|toImageResults|fromImageResults)\b/.test(source || "");
}

function usesScene3DCanvasResults(source) {
  return /\b(?:Scene3DCanvas|toScene3DResults|fromScene3DResults|toSceneDocumentResults|fromSceneDocumentResults)\b/.test(
    source || "",
  );
}

function isAudioCanvasArrayField(fieldKey, source, outputSchema) {
  return isComponentCanvasArrayField(fieldKey, source, outputSchema, {
    usesComponent: usesAudioCanvasResults,
    componentPattern: "AudioCanvas|toAudioResults|fromAudioResults",
    defaultFromName: "labels",
    allowTextSpanFallback: true,
  });
}

function isImageCanvasArrayField(fieldKey, source, outputSchema) {
  return isComponentCanvasArrayField(fieldKey, source, outputSchema, {
    usesComponent: usesImageCanvasResults,
    componentPattern: "ImageCanvas|toImageResults|fromImageResults",
    defaultFromName: "label",
  });
}

function isScene3DCanvasArrayField(fieldKey, source, outputSchema) {
  return isComponentCanvasArrayField(fieldKey, source, outputSchema, {
    usesComponent: usesScene3DCanvasResults,
    componentPattern:
      "Scene3DCanvas|toScene3DResults|fromScene3DResults|toSceneDocumentResults|fromSceneDocumentResults",
    defaultFromName: "cuboids",
  });
}

function resolveImageCanvasSpatialRegion(source, labelList) {
  const toolsMatch = /<ImageCanvas\b[\s\S]{0,800}?\btools\s*=\s*\{?\s*(\[[^\]]*\]|[A-Za-z_$][\w$]*)\s*\}?/.exec(
    source || "",
  );
  let rawToolsList = toolsMatch?.[1] ?? "";
  if (rawToolsList && !rawToolsList.startsWith("[")) {
    const constArrayMatch = new RegExp(`\\b(?:const|let|var)\\s+${escapeRegExp(rawToolsList)}\\s*=\\s*(\\[[^\\]]*\\])`).exec(
      source || "",
    );
    rawToolsList = constArrayMatch?.[1] ?? "";
  }
  if (rawToolsList) {
    const tools = [...rawToolsList.matchAll(/["']([^"']+)["']/g)]
      .map((m) => m[1])
      .filter((t) => t !== "pan" && t !== "eraser");
    if (tools.length === 1) {
      if (tools[0] === "polygon") {
        return { type: "polygonlabels", value: { points: [[10, 20], [30, 20], [30, 40]], polygonlabels: labelList } };
      }
      if (tools[0] === "ellipse") {
        return { type: "ellipselabels", value: { x: 10, y: 20, radiusX: 15, radiusY: 10, ellipselabels: labelList } };
      }
      if (tools[0] === "keypoint") {
        return { type: "keypointlabels", value: { x: 10, y: 20, keypointlabels: labelList } };
      }
      if (tools[0] === "brush") {
        return { type: "brushlabels", value: { format: "rle", rle: [0, 0, 0, 0], brushlabels: labelList } };
      }
    }
  }
  return {
    type: "rectanglelabels",
    value: { x: 10, y: 20, width: 30, height: 40, rectanglelabels: labelList },
  };
}

function resolveComponentToName(source, componentPattern, fallback, options = {}) {
  const constants = collectStringConstants(source);
  const helperRe = new RegExp(`(?:${componentPattern})\\s*\\([\\s\\S]{0,250}?\\btoName\\s*:\\s*([^,\\n}]+)`, "g");
  for (const helperMatch of (source || "").matchAll(helperRe)) {
    const resolved = resolveKeyExpression(helperMatch[1], constants)[0];
    if (resolved) return resolved;
  }
  const propRe = new RegExp(`(?:${componentPattern})[\\s\\S]{0,400}?\\btoName\\s*[:=]\\s*([^,\\n}>]+)`, "g");
  for (const propMatch of (source || "").matchAll(propRe)) {
    const resolved = resolveKeyExpression(propMatch[1], constants)[0];
    if (resolved) return resolved;
  }
  if (options.useToNameConst !== false) {
    const constToName = /\bTO_NAME\s*=\s*["']([^"']+)["']/.exec(source || "");
    if (constToName?.[1]) return constToName[1];
  }
  return fallback;
}

function getResultsBranchForField(fieldKey, source) {
  if (!fieldKey || !source) return "";
  const occurrence = getResultsOccurrenceForField(fieldKey, source);
  if (occurrence) {
    const fromName = /from_name\s*:\s*(?:[^\n,]{0,80}\|\|\s*)?["'][^"']*["']/i.exec(
      source.slice(occurrence.fromNameIndex),
    );
    if (fromName) {
      const start = occurrence.fromNameIndex + fromName[0].length;
      return source.slice(start, start + 400);
    }
  }
  const re = new RegExp(`from_name\\s*:\\s*["']${escapeRegExp(fieldKey)}["']([\\s\\S]{0,400})`, "i");
  const direct = re.exec(source)?.[1];
  if (direct) return direct;
  const fallbackRe = new RegExp(
    `from_name\\s*:\\s*[^\\n,]{0,80}\\|\\|\\s*["']${escapeRegExp(fieldKey)}["']([\\s\\S]{0,400})`,
    "i",
  );
  return fallbackRe.exec(source)?.[1] ?? "";
}

function inferToNameForField(fieldKey, source, outputSchema) {
  if (!source) return "data";
  const branch = getResultsBranchForField(fieldKey, source);
  const orFallback = /to_name\s*:\s*[^\n,]{0,80}\|\|\s*["']([^"']+)["']/.exec(branch);
  if (orFallback?.[1]) return orFallback[1];
  const direct = /to_name\s*:\s*["']([^"']+)["']/.exec(branch);
  if (direct?.[1]) return direct[1];
  const constants = collectStringConstants(source);
  const exprMatch = /\bto_name\s*:\s*([^\n,}]+)/.exec(branch);
  if (exprMatch?.[1]) {
    const resolved = resolveKeyExpression(exprMatch[1], constants)[0];
    if (resolved) return resolved;
  }
  const nearby = new RegExp(
    `["']${escapeRegExp(fieldKey)}["'][\\s\\S]{0,160}?to_name\\s*:\\s*(?:[^\\n,"']{0,80}\\|\\|\\s*)?["']([^"']+)["']`,
    "i",
  ).exec(source);
  if (nearby?.[1]) return nearby[1];
  const fromName = String.raw`from_name\s*:\s*(?:[^\n,]{0,80}\|\|\s*)?["']${escapeRegExp(fieldKey)}["']`;
  const toNameBefore = new RegExp(
    `\\bto_name\\s*:\\s*([^,\\n}]+)${SAME_RESULT_OBJECT_UNIT}{0,400}?${fromName}`,
    "i",
  ).exec(source);
  if (toNameBefore?.[1]) {
    const resolved = resolveKeyExpression(toNameBefore[1], constants)[0];
    if (resolved) return resolved;
  }
  if (isAudioCanvasArrayField(fieldKey, source, outputSchema)) {
    return resolveComponentToName(source, "AudioCanvas|toAudioResults|fromAudioResults", "audio");
  }
  if (isImageCanvasArrayField(fieldKey, source, outputSchema)) {
    return resolveComponentToName(source, "ImageCanvas|toImageResults|fromImageResults", "image");
  }
  if (isScene3DCanvasArrayField(fieldKey, source, outputSchema)) {
    return resolveComponentToName(
      source,
      "Scene3DCanvas|toScene3DResults|fromScene3DResults|toSceneDocumentResults|fromSceneDocumentResults",
      "scene",
    );
  }
  if (isNonSpatialChoiceBinding(fieldKey, source)) {
    return resolveComponentToName(
      source,
      "AnswerForm|answersToResults|ChoiceGroup|toChoicesResult",
      "data",
      { useToNameConst: false },
    );
  }
  return "data";
}

function isSpatialPerRegionArrayField(fieldKey, source, outputSchema) {
  const fieldDef = outputSchema?.properties?.[fieldKey];
  if (fieldDef?.["x-ls-type"] === "choices") return false;
  if (!source) return false;
  if (isNonSpatialChoiceBinding(fieldKey, source)) return false;
  if (
    isAudioCanvasArrayField(fieldKey, source, outputSchema) ||
    isImageCanvasArrayField(fieldKey, source, outputSchema) ||
    isScene3DCanvasArrayField(fieldKey, source, outputSchema)
  ) {
    return true;
  }
  const resultType = getResultsResultTypeForField(fieldKey, source);
  const items = Array.isArray(fieldDef?.items) ? fieldDef.items[0] : fieldDef?.items;
  const isEnumArray = Boolean(items && typeof items === "object" && "enum" in items);
  if (resultType === "labels" && isEnumArray && /\b_start\b/.test(source) && /\b_end\b/.test(source)) return true;
  if (resultType === "choices" || resultType === "labels" || resultType === "number" || resultType === "textarea") {
    return false;
  }
  if (resultType && isSpatialAnnotationResultType(resultType)) return true;
  if (/\brectanglelabels\b/.test(source) && /\b_(?:x|y|width|height)\b/.test(source)) return true;
  if (/\bbrushlabels\b/i.test(source) && /\b_(?:x|y|width|height)\b/.test(source)) return true;
  if (/\b(?:keypointlabels|polygonlabels|ellipselabels)\b/i.test(source) && /\b_(?:x|y|points|radiusX|radiusY)\b/.test(source)) {
    return true;
  }
  return textSpanOutputFieldKey(outputSchema) === fieldKey && /\b_(?:start|end)\b/.test(source);
}

function resolveSpatialPrompterRegion(source, labelList, outputSchema, fieldKey, inferredToName) {
  const fallbackToName = inferredToName || "data";
  if (fieldKey && isAudioCanvasArrayField(fieldKey, source, outputSchema)) {
    return {
      type: "labels",
      value: { start: 0, end: 5, labels: labelList },
      toName: inferredToName || resolveComponentToName(source, "AudioCanvas|toAudioResults|fromAudioResults", "audio"),
    };
  }
  if (fieldKey && isScene3DCanvasArrayField(fieldKey, source, outputSchema)) {
    return {
      type: "labels",
      value: { x: 0, y: 0, z: 0, l: 4.2, w: 1.9, h: 1.6, yaw: 0, pitch: 0, roll: 0, labels: labelList },
      toName:
        inferredToName ||
        resolveComponentToName(
          source,
          "Scene3DCanvas|toScene3DResults|fromScene3DResults|toSceneDocumentResults|fromSceneDocumentResults",
          "scene",
        ),
    };
  }
  if (fieldKey && isImageCanvasArrayField(fieldKey, source, outputSchema)) {
    const resolved = resolveImageCanvasSpatialRegion(source, labelList);
    return {
      ...resolved,
      toName: inferredToName || resolveComponentToName(source, "ImageCanvas|toImageResults|fromImageResults", "image"),
    };
  }
  const perFieldType = fieldKey ? getResultsResultTypeForField(fieldKey, source) : null;
  if (perFieldType === "rectanglelabels" || (/\brectanglelabels\b/.test(source) && /\b_(?:x|y|width|height)\b/.test(source))) {
    return { type: "rectanglelabels", value: { x: 10, y: 20, width: 30, height: 40, rectanglelabels: labelList }, toName: fallbackToName };
  }
  if (perFieldType === "polygonlabels") {
    return { type: "polygonlabels", value: { points: [[10, 20], [30, 20], [30, 40]], polygonlabels: labelList }, toName: fallbackToName };
  }
  if (perFieldType === "ellipselabels") {
    return { type: "ellipselabels", value: { x: 10, y: 20, radiusX: 15, radiusY: 10, ellipselabels: labelList }, toName: fallbackToName };
  }
  if (perFieldType === "brushlabels") {
    return { type: "brushlabels", value: { x: 10, y: 20, width: 30, height: 40, brushlabels: labelList }, toName: fallbackToName };
  }
  if (perFieldType === "keypointlabels" || /\bkeypointlabels\b/i.test(source)) {
    return { type: "keypointlabels", value: { x: 10, y: 20, keypointlabels: labelList }, toName: fallbackToName };
  }
  return { type: "labels", value: { start: 10, end: 20, text: "sample text", labels: labelList }, toName: fallbackToName };
}

function canonicalizeJson(value) {
  if (Array.isArray(value)) return value.map(canonicalizeJson);
  if (!value || typeof value !== "object") return value;
  const result = {};
  for (const key of Object.keys(value).sort()) {
    result[key] = canonicalizeJson(value[key]);
  }
  return result;
}

function canonicalizeAnnotationResults(results) {
  if (!Array.isArray(results)) return [];
  return results
    .map((result) => {
      if (!result || typeof result !== "object") return null;
      return canonicalizeJson({
        from_name: result.from_name,
        to_name: result.to_name,
        type: result.type,
        value: result.value,
      });
    })
    .filter((result) => result !== null)
    .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
}

// Matches by from_name and compares type and value. to_name belongs to the screen (it may write its own target name
// per field, while mock results carry a guessed one), so it is not compared here; the reload check still requires it to
// stay the same across save and reload. Same rule as the Interfaces editor (interface-utils.ts) and the Preview sandbox.
function expectedIsSubsetOfActual(expected, actual) {
  const actualByFromName = new Map();
  for (const item of actual) {
    if (item && typeof item.from_name === "string") actualByFromName.set(item.from_name, item);
  }
  for (const exp of expected) {
    const act = actualByFromName.get(exp.from_name);
    if (!act) return false;
    if (exp.type !== act.type) return false;
    const expValue = exp.value;
    const actValue = act.value;
    if (expValue && typeof expValue === "object" && !Array.isArray(expValue)) {
      for (const [k, v] of Object.entries(expValue)) {
        if (JSON.stringify(actValue?.[k]) !== JSON.stringify(v)) return false;
      }
    } else if (JSON.stringify(expValue) !== JSON.stringify(actValue)) {
      return false;
    }
  }
  return true;
}

function spatialValueHasPickedLabels(record, regionType) {
  if (Array.isArray(record.labels)) return true;
  if (typeof regionType === "string" && regionType.endsWith("labels") && regionType !== "labels" && Array.isArray(record[regionType])) {
    return true;
  }
  return Object.keys(record).some((key) => key.endsWith("labels") && key !== "labels" && Array.isArray(record[key]));
}

function outputToLsRegions(llmOutput, outputSchema, parseResults, getResults, toNames = ["data"], source = "") {
  const properties = outputSchema?.properties;
  if (!properties || !llmOutput) return [];
  const regions = [];
  for (const [fieldKey, fieldDef] of Object.entries(properties)) {
    const value = llmOutput[fieldKey];
    if (value === undefined || value === null || !fieldDef || typeof fieldDef !== "object") continue;
    let fieldType = fieldDef.type ?? "string";
    if (Array.isArray(fieldType)) fieldType = fieldType.find((t) => t !== "null") ?? "string";
    const lsType = fieldDef["x-ls-type"];
    const hasEnum = Array.isArray(fieldDef.enum) && fieldDef.enum.length > 0;
    const inferredToName = inferToNameForField(fieldKey, source, outputSchema);
    const region = { id: `mock-${fieldKey}`, from_name: fieldKey, to_name: inferredToName };

    if (lsType === "rating") {
      region.type = "rating";
      region.value = { rating: typeof value === "number" ? value : 1 };
    } else if (lsType === "pairwise") {
      region.type = "pairwise";
      region.value = { selected: "left" };
    } else if (lsType === "taxonomy") {
      region.type = "taxonomy";
      region.value = { taxonomy: [Array.isArray(value) ? value.map(String) : [String(value)]] };
    } else if (lsType === "datetime") {
      region.type = "datetime";
      region.value = { datetime: String(value) };
    } else if (lsType === "ranker") {
      region.type = "ranker";
      region.value = { ranker: { default: Array.isArray(value) ? value.map(String) : [String(value)] } };
    } else if (fieldType === "string" && hasEnum) {
      region.type = "choices";
      region.value = { choices: typeof value === "string" ? [value] : value };
    } else if (fieldType === "string") {
      region.type = "textarea";
      region.value = { text: typeof value === "string" ? [value] : value };
    } else if (fieldType === "number" || fieldType === "integer") {
      region.type = "number";
      region.value = { number: value };
    } else if (fieldType === "boolean") {
      region.type = "choices";
      region.value = { choices: [value === true ? "True" : value === false ? "False" : String(value)] };
    } else if (fieldType === "array") {
      if (isSpatialPerRegionArrayField(fieldKey, source, outputSchema)) {
        const labelList = Array.isArray(value) ? value : [value];
        const spatial = resolveSpatialPrompterRegion(source, labelList, outputSchema, fieldKey, inferredToName);
        regions.push({
          id: `mock-${fieldKey}`,
          from_name: fieldKey,
          to_name: spatial.toName ?? inferredToName,
          type: spatial.type,
          value: spatial.value,
        });
        continue;
      }
      const items = Array.isArray(fieldDef.items) ? fieldDef.items[0] : fieldDef.items;
      const hasItemsEnum = Boolean(items && typeof items === "object" && "enum" in items);
      const candidateToNames = [inferredToName, ...toNames.filter((name) => name !== inferredToName)];
      const candidates = buildArrayCandidateRegions(fieldKey, value, candidateToNames, { hasItemsEnum });
      let chosen = candidates[0];
      if (lsType !== "choices" && typeof parseResults === "function") {
        let fallbackParsed = null;
        let fallbackRoundTrip = null;
        for (const candidate of candidates) {
          try {
            const parsed = parseResults([candidate]);
            const parsedRegions = Array.isArray(parsed) ? parsed : (parsed?.regions ?? []);
            if (parsedRegions.length > 0) {
              if (!fallbackParsed) fallbackParsed = candidate;
              if (typeof getResults === "function") {
                const parsedRelations = Array.isArray(parsed) ? [] : (parsed?.relations ?? []);
                const reSerialized = getResults(parsedRegions, parsedRelations);
                if (Array.isArray(reSerialized) && reSerialized.length > 0) {
                  if (!fallbackRoundTrip) fallbackRoundTrip = candidate;
                  if (
                    expectedIsSubsetOfActual(
                      canonicalizeAnnotationResults([candidate]),
                      canonicalizeAnnotationResults(reSerialized),
                    )
                  ) {
                    chosen = candidate;
                    fallbackParsed = null;
                    fallbackRoundTrip = null;
                    break;
                  }
                }
              } else {
                chosen = candidate;
                fallbackParsed = null;
                break;
              }
            }
          } catch {
            // Try next candidate shape
          }
        }
        if (fallbackRoundTrip) chosen = fallbackRoundTrip;
        else if (fallbackParsed) chosen = fallbackParsed;
      }
      regions.push(chosen);
      continue;
    } else {
      region.type = "textarea";
      region.value = { text: [String(value)] };
    }
    regions.push(region);
  }
  return regions;
}

/**
 * FIT-3891: the server saves an unmarked array-of-object output field as "labels" results and rejects a classic type
 * such as "choices" on submit. The mock round trip above skips array-of-object fields, so this check reads the type
 * getResults emits for each such field. Custom container types (e.g. "documentai") are left alone.
 */
// `runtimeResults` is what getResults actually emitted in the consistency round trip; it is the source of truth for
// each field's result type, so a from_name or type written as a constant is still seen (FIT-3891). The source regex is
// only a fallback for fields the round trip did not reach.
function validateArrayOfObjectResultTypes(mod, source, runtimeResults) {
  const properties = mod.outputSchema?.properties;
  if (!properties || typeof properties !== "object") return [];
  const runtimeTypes = new Map();
  for (const r of Array.isArray(runtimeResults) ? runtimeResults : []) {
    if (!r || typeof r.from_name !== "string" || typeof r.type !== "string") continue;
    if (!runtimeTypes.has(r.from_name)) runtimeTypes.set(r.from_name, new Set());
    runtimeTypes.get(r.from_name).add(r.type);
  }
  // Classic result types the server rejects on an unmarked array-of-object field (it expects "labels"). Declared here,
  // not at module scope: validate() runs at import time, before later top-level constants are initialized.
  // Mirrors the server's rule (FIT-3891): a classic LS type (_EXPLICIT_LS_RESULT_TYPES) or "submission" needs
  // "labels" or an explicit marker; any other type is the interface's own container (e.g. Document AI's "documentai").
  const classicMismatchTypes = new Set([
    "choices", "number", "rating", "textarea", "datetime", "pairwise", "ranker", "taxonomy",
    "videorectangle", "videovector", "videomasks", "timelinelabels", "chatmessage", "submission",
  ]);
  const messages = [];
  for (const [key, rawDef] of Object.entries(properties)) {
    if (!rawDef || typeof rawDef !== "object" || rawDef["x-ls-type"] || rawDef["x-ls-region"]) continue;
    let fieldType = rawDef.type ?? "string";
    if (Array.isArray(fieldType)) fieldType = fieldType.find((t) => t !== "null") ?? "string";
    const items = Array.isArray(rawDef.items) ? rawDef.items[0] : rawDef.items;
    if (fieldType !== "array" || items?.type !== "object") continue;
    if (!runtimeTypes.has(key)) {
      for (const type of probeArrayFieldResultTypes(mod, source, key, items)) {
        if (!runtimeTypes.has(key)) runtimeTypes.set(key, new Set());
        runtimeTypes.get(key).add(type);
      }
    }
    const candidates = runtimeTypes.has(key)
      ? [...runtimeTypes.get(key)]
      : source
        ? [getResultsResultTypeForField(key, source)]
        : [];
    const emitted = candidates.find((type) => classicMismatchTypes.has(type));
    if (!emitted) continue;
    messages.push(
      `Result field "${key}" has type "${emitted}" but expected "labels": "${key}" is an array of objects in ` +
        `outputSchema, which Label Studio saves as "labels" results, so a real submit rejects "${emitted}". Emit ` +
        `type "labels" (value: { labels: [...], ... }) from getResults, or declare the field differently.`,
    );
  }
  return messages;
}

// The mock round trip skips array-of-object fields, so probe each one directly: hand parseResults a stored result for
// the field (as "labels" and as "choices", the two shapes Screens read back) and record the types getResults emits for
// it. Runs the module's real code, so constants and helpers that build from_name/type are seen.
function probeArrayFieldResultTypes(mod, source, key, items) {
  if (typeof mod.parseResults !== "function" || typeof mod.getResults !== "function") return [];
  const sampleFor = (def) => {
    if (Array.isArray(def?.enum) && def.enum.length > 0) return def.enum[0];
    const t = Array.isArray(def?.type) ? def.type.find((x) => x !== "null") : def?.type;
    if (t === "number" || t === "integer") return 1;
    if (t === "boolean") return true;
    if (t === "array") return [sampleFor(def.items ?? {})];
    return "sample";
  };
  const itemValue = {};
  for (const [prop, def] of Object.entries(items?.properties ?? {})) itemValue[prop] = sampleFor(def);
  const label = Object.values(itemValue).find((v) => typeof v === "string") ?? "sample";
  const toNames = [...inferCandidateToNames(mod, source)];
  const toName = toNames[0] ?? "data";
  // A Screen that keeps results it does not own returns the stored result as is, so a type equal to the probe's own
  // input only counts when both probes produce it; a type the Screen changed the result to always counts.
  const emittedBy = new Map();
  for (const type of ["labels", "choices"]) {
    const stored = [
      {
        id: `probe-${type}`,
        from_name: key,
        to_name: toName,
        type,
        value: { ...itemValue, labels: [label], choices: [label], start: 0, end: 1, x: 10, y: 10, width: 10, height: 10 },
      },
    ];
    try {
      const parsed = mod.parseResults(stored);
      const regions = Array.isArray(parsed) ? parsed : (parsed?.regions ?? []);
      const relations = Array.isArray(parsed) ? [] : (parsed?.relations ?? []);
      if (!regions.length) continue;
      const out = mod.getResults(regions, relations);
      for (const r of Array.isArray(out) ? out : []) {
        if (r?.from_name !== key || typeof r.type !== "string") continue;
        if (!emittedBy.has(r.type)) emittedBy.set(r.type, new Set());
        emittedBy.get(r.type).add(type);
      }
    } catch {
      // A Screen that cannot read this shape back is reported by the round-trip layers, not here.
    }
  }
  return [...emittedBy].filter(([emitted, inputs]) => inputs.size === 2 || !inputs.has(emitted)).map(([emitted]) => emitted);
}

function validateArrayOutputSerialization(mod, source, mockResults) {
  const outputSchema = mod.outputSchema;
  const getResults = mod.getResults;
  if (!outputSchema || typeof outputSchema !== "object" || typeof getResults !== "function") {
    return { ok: true, skipped: true };
  }
  const properties = outputSchema.properties;
  if (!properties || typeof properties !== "object") return { ok: true, skipped: true };

  const failures = [];
  const resultsByFromName = new Map();
  for (const r of mockResults || []) {
    if (r && typeof r === "object" && typeof r.from_name === "string") resultsByFromName.set(r.from_name, r);
  }

  for (const [key, rawDef] of Object.entries(properties)) {
    if (!rawDef || typeof rawDef !== "object") continue;
    let fieldType = rawDef.type ?? "string";
    if (Array.isArray(fieldType)) fieldType = fieldType.find((t) => t !== "null") ?? "string";
    if (fieldType !== "array") continue;
    const lsType = rawDef["x-ls-type"];
    if (lsType && ["ranker", "taxonomy", "videorectangle", "videovector", "videobrush", "timelinelabels", "timeserieslabels"].includes(lsType)) {
      continue;
    }
    const items = Array.isArray(rawDef.items) ? rawDef.items[0] : rawDef.items;
    if (items?.type === "object") continue;
    const hasEnum = items && typeof items === "object" && "enum" in items;
    const isSpatial = hasEnum && isSpatialPerRegionArrayField(key, source, outputSchema);
    const probe = resultsByFromName.get(key);
    if (!probe) continue;

    // Only enforce enum_choices / spatial_per_region when the probe itself is choices or spatial
    // (leave custom non-spatial types like timeserieslabels/timelinelabels untouched).
    if (!isSpatial && hasEnum && probe.type !== "choices") continue;

    if (isSpatial) {
      if (probe.type === "choices") {
        failures.push(`Field "${key}" uses spatial per-region output, not "choices".`);
      }
      const val = probe.value;
      if (!val || typeof val !== "object" || Array.isArray(val)) {
        failures.push(`Field "${key}" must serialize each spatial region with an object value.`);
      } else {
        const hasCoords = "x" in val && "y" in val;
        const hasPoints = "points" in val;
        const hasSpan = "start" in val && "end" in val;
        const has3DCuboid = ["x", "y", "z", "l", "w", "h"].every((k) => typeof val[k] === "number");
        const hasRle = probe.type === "brushlabels" && Array.isArray(val.rle);
        const hasSequence = Array.isArray(val.sequence);
        if (!hasCoords && !hasPoints && !hasSpan && !has3DCuboid && !hasRle && !hasSequence) {
          failures.push(`Field "${key}" must include coordinates (x, y), 3D cuboid (x,y,z,l,w,h), points, or span (start, end).`);
        }
        if (!spatialValueHasPickedLabels(val, probe.type)) {
          failures.push(`Field "${key}" must include a spatial label key (e.g. rectanglelabels, labels) for the picked category.`);
        }
      }
    }
  }

  if (failures.length === 0) return { ok: true };
  return { ok: false, error: `Array output serialization validation failed:\n${failures.join("\n")}` };
}

function validateOutputSchemaConsistency(mod, source, observed = {}) {
  const outputSchema = mod.outputSchema;
  const parseResults = mod.parseResults;
  const getResults = mod.getResults;
  if (!outputSchema || typeof outputSchema !== "object" || typeof parseResults !== "function") {
    return { ok: true, skipped: true };
  }
  const properties = outputSchema.properties;
  if (!properties || Object.keys(properties).length === 0) return { ok: true, skipped: true };
  const mockLlmOutput = generateMockLlmOutput(outputSchema);
  const testedFields = Object.keys(mockLlmOutput);
  if (testedFields.length === 0) return { ok: true, skipped: true };

  const toNames = inferCandidateToNames(mod, source);
  const mockResults = outputToLsRegions(mockLlmOutput, outputSchema, parseResults, getResults, toNames, source);
  if (mockResults.length === 0) {
    return {
      ok: false,
      error: `outputSchema declares ${testedFields.length} fields (${testedFields.join(", ")}) but none produced valid LS annotation results. Check that property types are valid (string, number, boolean, array).`,
    };
  }
  let parsed;
  try {
    parsed = parseResults(mockResults);
  } catch (err) {
    return {
      ok: false,
      error: `parseResults crashed when given Prompter-style annotation results: ${err instanceof Error ? err.message : String(err)}. Each outputSchema property key becomes a from_name in the annotation results — fix parseResults to handle: ${testedFields.join(", ")}.`,
    };
  }
  const regions = Array.isArray(parsed) ? parsed : (parsed?.regions ?? []);
  const relations = Array.isArray(parsed) ? [] : (parsed?.relations ?? []);
  if (regions.length === 0 && mockResults.length > 0) {
    return {
      ok: false,
      error: `parseResults returned 0 regions for ${mockResults.length} annotation results. parseResults must return \`{ regions: [...] }\` with one region per annotation result. Each result has from_name matching an outputSchema key — handle: ${testedFields.join(", ")}.`,
    };
  }
  if (typeof getResults === "function" && regions.length > 0) {
    let reSerialized;
    try {
      reSerialized = getResults(regions, relations);
    } catch (err) {
      return {
        ok: false,
        error: `getResults crashed when re-serializing parsed outputSchema results: ${err instanceof Error ? err.message : String(err)}.`,
      };
    }
    if (Array.isArray(reSerialized)) observed.results = reSerialized;
    if (!Array.isArray(reSerialized) || reSerialized.length === 0) {
      return {
        ok: false,
        error: `Annotation round-trip failed: parseResults produced ${regions.length} region(s) for outputSchema fields (${testedFields.join(", ")}), but getResults serialized 0 results back. Ensure parsed regions preserve all fields required by getResults.`,
      };
    }
    const arrayCheck = validateArrayOutputSerialization(mod, source, reSerialized);
    if (!arrayCheck.ok && arrayCheck.error) {
      return arrayCheck;
    }
    const expected = canonicalizeAnnotationResults(mockResults);
    const actual = canonicalizeAnnotationResults(reSerialized);
    if (!expectedIsSubsetOfActual(expected, actual)) {
      return {
        ok: false,
        error: `Annotation round-trip validation failed: parseResults handled Prompter-style results, but getResults did not serialize the same from_name/type/value fields back.`,
      };
    }
    try {
      const reparsed = parseResults(reSerialized);
      const reparsedRegions = Array.isArray(reparsed) ? reparsed : (reparsed?.regions ?? []);
      const reparsedRelations = Array.isArray(reparsed) ? [] : (reparsed?.relations ?? []);
      const reloaded = canonicalizeAnnotationResults(getResults(reparsedRegions, reparsedRelations));
      if (JSON.stringify(reloaded) !== JSON.stringify(actual)) {
        return {
          ok: false,
          error: "Annotation round-trip validation failed: saved results do not remain stable after parseResults reloads them.",
        };
      }
    } catch (err) {
      return {
        ok: false,
        error: `Annotation round-trip validation failed when reloading getResults output: ${err instanceof Error ? err.message : String(err)}.`,
      };
    }
  }
  return { ok: true };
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

function seedRegions() {
  // Generic ScreenRegion-shaped seed. Modules may filter on region ids/types
  // they don't recognise (returning []), which is fine — round-trip is a
  // smoke test, not a deep-equality check.
  return [
    {
      id: "seed-region-1",
      type: "choice",
      labels: ["Seed"],
      colors: ["#10b981"],
      score: null,
      hidden: false,
      locked: false,
      selected: false,
      parentId: null,
      text: "",
    },
  ];
}

function runSafe(fn, onError) {
  try {
    return fn();
  } catch (e) {
    onError(e instanceof Error ? e : new Error(String(e)));
    return undefined;
  }
}

// ── bounded image panning check (FIT-3939 / FIT-3970) ──────────────────
function stripCommentsAndQuotedStrings(source) {
  let out = "";
  const len = source.length;
  for (let i = 0; i < len; i += 1) {
    const ch = source[i];
    const next = source[i + 1];
    if (ch === "/" && next === "/") {
      out += "  ";
      i += 1;
      while (i + 1 < len && source[i + 1] !== "\n") {
        out += " ";
        i += 1;
      }
      continue;
    }
    if (ch === "/" && next === "*") {
      out += "  ";
      i += 1;
      while (i + 1 < len) {
        i += 1;
        if (source[i] === "*" && source[i + 1] === "/") {
          out += "  ";
          i += 1;
          break;
        }
        out += source[i] === "\n" ? "\n" : " ";
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      out += ch;
      while (i + 1 < len) {
        i += 1;
        if (source[i] === "\\") {
          out += "  ";
          i += 1;
          continue;
        }
        if (source[i] === ch) {
          out += ch;
          break;
        }
        out += source[i] === "\n" ? "\n" : " ";
      }
      continue;
    }
    out += ch;
  }
  return out;
}

function extractBalancedSegment(code, openIdx, openChar, closeChar) {
  if (openIdx < 0 || code[openIdx] !== openChar) return null;
  let depth = 0;
  for (let i = openIdx; i < code.length; i += 1) {
    const ch = code[i];
    if (ch === openChar) depth += 1;
    else if (ch === closeChar) {
      depth -= 1;
      if (depth === 0) return { inner: code.slice(openIdx + 1, i), end: i };
    }
  }
  return null;
}

function countTopLevelCallArgs(argsText) {
  const trimmed = argsText.trim();
  if (!trimmed) return 0;
  let count = 1;
  let paren = 0;
  let brace = 0;
  let bracket = 0;
  for (let i = 0; i < trimmed.length; i += 1) {
    const ch = trimmed[i];
    if (ch === "(") paren += 1;
    else if (ch === ")") paren -= 1;
    else if (ch === "{") brace += 1;
    else if (ch === "}") brace -= 1;
    else if (ch === "[") bracket += 1;
    else if (ch === "]") bracket -= 1;
    else if (ch === "," && paren === 0 && brace === 0 && bracket === 0) count += 1;
  }
  return count;
}

function hasMinAndMaxClamp(text) {
  return /\bMath\.min\s*\(/.test(text) && /\bMath\.max\s*\(/.test(text);
}

function enclosingContextBefore(code, index) {
  const start = Math.max(0, index - 500);
  const windowText = code.slice(start, index);
  // Trim to the enclosing function/arrow header if present so unrelated code above doesn't leak in.
  const lines = windowText.split("\n");
  return lines.slice(-14).join("\n");
}

function isZeroOrResetPanArgs(argsText) {
  const compact = argsText.replace(/\s+/g, "");
  return /^\{\s*(?:x:0,y:0|y:0,x:0)\s*\}$/.test(compact) || compact === "0" || compact === "FIT_VIEW";
}

// Port of interface-utils.ts:validatePersistentAnnotationState (FIT-4000). Keep the regexes identical so
// `interface validate` and Save in Create Interface give the same verdict. Declared inside the function:
// main() runs at module load, before module-level consts below it are initialised.
function validatePersistentAnnotationState(source, options = {}) {
  const SHELL_MUTATION_NAMES =
    "addRegion|updateRegion|updateRegions|deleteRegion|deleteRegions|applyRegionTransaction|addRelation|updateRelation|deleteRelation";
  const SHELL_MUTATION_CALL_RE = new RegExp(String.raw`\b(?:props\.)?(?:${SHELL_MUTATION_NAMES})\s*(?:\?\.)?\s*\(`);
  const SHELL_MUTATION_FALLBACK_CALL_RE = new RegExp(String.raw`\(\s*(?:props\.)?(?:${SHELL_MUTATION_NAMES})\s*\|\|`);
  // JSX prop (addRegion={props.addRegion}) or object property spread onto a component (wire(): onAddRegion: props.addRegion).
  const SHELL_MUTATION_PASSED_AS_PROP_RE = new RegExp(
    String.raw`(?:=\s*\{\s*|\b[A-Za-z_$][\w$]*\s*:\s*)(?:props\.)?(?:${SHELL_MUTATION_NAMES})(?=\s*[,}\n])`,
  );
  if (!options.hasOutputSchema) return { ok: true, skipped: true };
  if (!/\b(?:React\.)?useState\s*\(/.test(source)) return { ok: true, skipped: true };
  const hasInteractiveHandler =
    /\bon(?:Click|Change|Input|MouseDown|MouseUp|PointerDown|PointerUp|KeyDown|KeyUp|Submit)\s*=/.test(source) ||
    /\baddEventListener\s*\(/.test(source);
  if (!hasInteractiveHandler) return { ok: true, skipped: true };
  if (
    SHELL_MUTATION_CALL_RE.test(source) ||
    SHELL_MUTATION_FALLBACK_CALL_RE.test(source) ||
    SHELL_MUTATION_PASSED_AS_PROP_RE.test(source)
  ) {
    return { ok: true };
  }
  return {
    ok: false,
    error: [
      "Annotation persistence validation failed:",
      "",
      "This interface appears to update local React state from user interactions, but it does not call shell mutation callbacks such as props.addRegion or props.updateRegion.",
      "Annotation values stored only in useState look interactive in preview but are not owned by the editor shell and will not reliably save or reload.",
    ].join("\n"),
  };
}

function validateImagePanBounds(source) {
  if (!source || typeof source !== "string") return { ok: true };
  const code = stripCommentsAndQuotedStrings(source);
  const hasImageSurface =
    /<img\b/i.test(code) || /\bReact\.createElement\s*\(\s*["']img["']/.test(source) || /\.drawImage\s*\(/.test(code);
  if (!hasImageSurface) return { ok: true };

  // 1a. Legacy/unbounded panView definition (`function panView(view, dx, dy) { return { ...view, x: ..., y: ... }; }`).
  const panViewFnRe = /\bfunction\s+panView\s*\(/g;
  for (const match of code.matchAll(panViewFnRe)) {
    const openParen = match.index + match[0].length - 1;
    const params = extractBalancedSegment(code, openParen, "(", ")");
    if (!params) continue;
    const paramCount = countTopLevelCallArgs(params.inner);
    const bodyStart = code.indexOf("{", params.end);
    const body = bodyStart >= 0 ? extractBalancedSegment(code, bodyStart, "{", "}") : null;
    const bodyText = body ? body.inner : "";
    if (
      (paramCount >= 2 && paramCount <= 3) ||
      (paramCount >= 2 && !hasMinAndMaxClamp(bodyText) && !PAN_CLAMP_HELPER_RE.test(bodyText) && !GENERIC_CLAMP_CALL_RE.test(bodyText))
    ) {
      return {
        ok: false,
        error:
          "Image panning must stay bounded inside the canvas viewport: `panView` must accept viewport and fitted image dimensions and clamp pan offsets (or use `window.InterfaceComponents.ImageCanvas`).",
      };
    }
  }

  const panViewArrowRe = /\b(?:const|let|var)\s+panView\s*=\s*\(/g;
  for (const match of code.matchAll(panViewArrowRe)) {
    const openParen = match.index + match[0].length - 1;
    const params = extractBalancedSegment(code, openParen, "(", ")");
    if (!params) continue;
    const paramCount = countTopLevelCallArgs(params.inner);
    const afterArrow = code.indexOf("=>", params.end);
    if (afterArrow < 0) continue;
    const rest = code.slice(afterArrow + 2).trimStart();
    let bodyText = rest.slice(0, 300);
    if (rest.startsWith("{")) {
      const braceIdx = code.indexOf("{", afterArrow + 2);
      const body = extractBalancedSegment(code, braceIdx, "{", "}");
      if (body) bodyText = body.inner;
    }
    if (
      (paramCount >= 2 && paramCount <= 3) ||
      (paramCount >= 2 && !hasMinAndMaxClamp(bodyText) && !PAN_CLAMP_HELPER_RE.test(bodyText) && !GENERIC_CLAMP_CALL_RE.test(bodyText))
    ) {
      return {
        ok: false,
        error:
          "Image panning must stay bounded inside the canvas viewport: `panView` must accept viewport and fitted image dimensions and clamp pan offsets (or use `window.InterfaceComponents.ImageCanvas`).",
      };
    }
  }

  // 1b. Standalone 2- or 3-argument `panView(v, dx, dy)` calls (missing viewportEl, fittedWidth, fittedHeight).
  const panViewCallRe = /(?<![\w.$])panView\s*\(/g;
  for (const match of code.matchAll(panViewCallRe)) {
    const prefix = code.slice(Math.max(0, match.index - 20), match.index);
    if (/\bfunction\s+$/.test(prefix)) continue;
    const openParen = match.index + match[0].length - 1;
    const args = extractBalancedSegment(code, openParen, "(", ")");
    if (!args) continue;
    const argCount = countTopLevelCallArgs(args.inner);
    if (argCount === 2 || argCount === 3) {
      return {
        ok: false,
        error:
          "Image panning must stay bounded inside the canvas viewport: pass `(view, dx, dy, viewportRef.current, fitted.width, fitted.height)` to `panView` (or use `window.InterfaceComponents.ImageCanvas`) so the image cannot be dragged outside the canvas.",
      };
    }
  }

  // 2. Hand-rolled pointer-drag pan setters (`setPan`, `setPanOffset`, `setView`, etc.) without bounds clamping.
  if (PAN_CLAMP_HELPER_RE.test(code)) {
    return { ok: true };
  }

  const checkSetter = (re, isGenericViewSetter) => {
    for (const match of code.matchAll(re)) {
      const openParen = match.index + match[0].length - 1;
      const args = extractBalancedSegment(code, openParen, "(", ")");
      if (!args) continue;
      const argText = args.inner;
      if (!argText.trim() || isZeroOrResetPanArgs(argText)) continue;
      if (/\bpanView\s*\(/.test(argText)) continue;
      if (hasMinAndMaxClamp(argText) || GENERIC_CLAMP_CALL_RE.test(argText)) continue;

      const preceding = enclosingContextBefore(code, match.index);
      if (hasMinAndMaxClamp(preceding) || GENERIC_CLAMP_CALL_RE.test(preceding)) continue;

      const setterName = match[0].replace(/\s*\($/, "");
      const isSingleAxisPan = /Pan[XY]$/.test(setterName);
      const setsXY = /\bx\s*:/.test(argText) && /\by\s*:/.test(argText);
      const setsPanXY = /\bpanX\s*:/.test(argText) && /\bpanY\s*:/.test(argText);
      const setsTranslateXY = /\btranslateX\s*:/.test(argText) && /\btranslateY\s*:/.test(argText);
      const setsCoords = isSingleAxisPan || setsXY || setsPanXY || setsTranslateXY;
      if (!setsCoords) continue;

      // Zoom-anchoring updates scale/zoom or multiply/divide by zoom scale; skip those so only pan drags flag.
      if (isGenericViewSetter && /\b(?:scale|zoom)\s*:/.test(argText)) continue;
      if (!isGenericViewSetter && /[*/]/.test(argText) && !/\b(?:clientX|clientY|movementX|movementY|pageX|pageY)\b/.test(argText)) {
        continue;
      }

      const hasArithInArgs = /[+-]/.test(argText);
      const hasPointerDelta =
        PAN_DELTA_TOKEN_RE.test(argText) ||
        (PAN_DELTA_TOKEN_RE.test(preceding) && /[+-]/.test(preceding));
      const looksLikeUnboundedPan = isGenericViewSetter
        ? hasArithInArgs && hasPointerDelta
        : hasPointerDelta && (hasArithInArgs || /\b(?:clientX|clientY|movementX|movementY|pageX|pageY)\b/.test(preceding));

      if (looksLikeUnboundedPan) {
        return {
          ok: false,
          error:
            `Unbounded image pan detected in \`${setterName}(...)\`: clamp pan offsets against the viewport and displayed image dimensions (or use \`window.InterfaceComponents.ImageCanvas\` / bounded \`panView(v, dx, dy, viewportRef.current, fitted.width, fitted.height)\`) so the image cannot be dragged outside the canvas boundaries.`,
        };
      }
    }
    return { ok: true };
  };

  const dedicatedResult = checkSetter(DEDICATED_PAN_SETTER_RE, false);
  if (!dedicatedResult.ok) return dedicatedResult;
  return checkSetter(GENERIC_VIEW_SETTER_RE, true);
}
