// Browser-driven scenario validator for HumanSignal custom interfaces.
//
// Runs an interface module in a minimal React/Playwright harness, lets each
// scenario execute browser actions with Playwright, then validates
// serialization, deserialization, and the Label Studio AnnotationResult shape.

import { existsSync, readFileSync } from "node:fs";
import { dirname, extname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { chromium } from "playwright";
import { transform } from "sucrase";

const filePath = process.argv[2];
const scenarioPath = process.argv[3];
const scenarioNameFilter = process.env.LS_INTERFACE_SCENARIO_FILTER || "";

if (!filePath || !scenarioPath || !existsSync(filePath) || !existsSync(scenarioPath)) {
  process.stderr.write("usage: node scenario-runner.mjs <file.jsx> <scenarios.js>\n");
  process.exit(2);
}

const PASSTHROUGH_STEP_KEYS = new Set(["then", "toJSON", "constructor", "inspect"]);

const SPATIAL_AND_LABELED_ARRAY_TYPES = new Set([
  "rectanglelabels",
  "polygonlabels",
  "multipolygonlabels",
  "poselabels",
  "cuboidlabels",
  "ellipselabels",
  "keypointlabels",
  "brushlabels",
  "bitmasklabels",
  "vectorlabels",
  "ocrlabels",
  "labels",
  "hypertextlabels",
  "paragraphlabels",
  "timeserieslabels",
  "timelinelabels",
  "videorectangle",
  "videovector",
  "videomasks",
  "taxonomy",
  "ranker",
]);

const PROXY_BUILTINS = new Set([
  "load",
  "isLoaded",
  "getLoaded",
  "createSandboxedWorker",
  "useComponentHotkeys",
  "matchesHotkey",
  "parseHotkeyCombo",
  "isInputElement",
  "resolveAssignedHotkey",
  "default",
  "__esModule",
]);

const report = await run().catch((error) => ({
  ok: false,
  file: filePath,
  scenarioFile: scenarioPath,
  errors: [{ stage: "runner", message: errorMessage(error) }],
  scenarios: [],
}));

process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
process.exitCode = report.ok ? 0 : 1;

async function run() {
  const errors = [];
  const warnings = [];

  let scenarios = [];
  try {
    scenarios = await loadScenarioModule(scenarioPath);
    if (scenarioNameFilter) {
      scenarios = scenarios.filter(
        (scenario) => typeof scenario?.name === "string" && scenario.name.includes(scenarioNameFilter),
      );
      if (scenarios.length === 0) {
        errors.push({
          stage: "scenario-file",
          message: `No scenarios matched LS_INTERFACE_SCENARIO_FILTER=${JSON.stringify(scenarioNameFilter)}.`,
        });
      }
    }
  } catch (error) {
    errors.push({ stage: "scenario-file", message: errorMessage(error) });
  }

  const scriptPaths = getScriptPaths();
  for (const [name, path] of Object.entries(scriptPaths)) {
    if (!existsSync(path)) {
      errors.push({ stage: "deps", message: `Missing ${name} browser bundle at ${path}. Run ls_interface.py validate again to install deps.` });
    }
  }

  let compiledBody = "";
  try {
    compiledBody = compile(readFileSync(filePath, "utf8"));
  } catch (error) {
    errors.push({ stage: "compile", message: errorMessage(error) });
  }

  if (errors.length > 0) {
    return {
      ok: false,
      file: filePath,
      scenarioFile: scenarioPath,
      errors,
      warnings,
      scenarios: [],
    };
  }

  const browser = await chromium.launch({ headless: true });
  const scenarioReports = [];
  try {
    for (const [index, scenario] of scenarios.entries()) {
      scenarioReports.push(await runScenario(browser, compiledBody, scenario, index, scriptPaths));
    }
  } finally {
    await browser.close();
  }

  return {
    ok: scenarioReports.every((scenario) => scenario.ok),
    file: filePath,
    scenarioFile: scenarioPath,
    errors,
    warnings,
    scenarios: scenarioReports,
  };
}

async function runScenario(browser, compiledBody, scenario, index, scriptPaths) {
  const name = scenario?.name || `scenario ${index + 1}`;
  const errors = [];
  const warnings = [];
  let results = [];
  let roundTripResults = [];
  let parsed = null;

  const plan = planScenarioSteps(scenario);

  validateScenarioDefinition(scenario, errors);
  if (errors.length > 0) {
    return {
      name,
      ok: false,
      errors,
      warnings,
      steps: plan.map((step) => ({ ...step, label: step.template, status: "not-reached", durationMs: 0 })),
      results,
      parsed,
      roundTripResults,
    };
  }

  const tracker = createStepTracker(scenario, plan);

  const page = await browser.newPage({ viewport: { width: 1024, height: 768 } });

  try {
    const scenarioData = serializeScenarioForHarness(scenario);
    const editorBundleUrl = (process.env.LS_INTERFACE_EDITOR_BUNDLE_URL || "").replace(/\/+$/, "");
    const componentRefs = detectScreenComponentRefs(compiledBody);

    if (editorBundleUrl) {
      await page.goto(`${editorBundleUrl}/interface-shell.html`, { waitUntil: "domcontentloaded" });
      await page.waitForFunction(
        () => Boolean(window.React && window.ReactDOM && window.InterfaceComponents),
        null,
        { timeout: 15000 },
      );
      if (componentRefs.length > 0) {
        await page.evaluate(async (refs) => {
          if (window.InterfaceComponents && typeof window.InterfaceComponents.load === "function") {
            await Promise.all(
              refs.map((ref) => Promise.resolve(window.InterfaceComponents.load(ref)).catch(() => null)),
            );
          }
        }, componentRefs);
      }
    } else {
      if (componentRefs.length > 0) {
        throw new Error(
          "Screen references window.InterfaceComponents, which requires the Label Studio editor-standalone bundle. " +
            "Set LABEL_STUDIO_URL (or pass --lse-url) and LABEL_STUDIO_API_KEY (or pass --token) to fetch it, " +
            "or run 'label-studio-sdk interface preview' once to populate the local cache.",
        );
      }
      await page.setContent(`
        <!doctype html>
        <html>
          <head>
            <meta charset="utf-8" />
            <style>
              html, body, #root {
                width: 100%;
                min-height: 100%;
                margin: 0;
              }
              body {
                font-family: Arial, sans-serif;
              }
              * {
                box-sizing: border-box;
              }
            </style>
          </head>
          <body><div id="root"></div></body>
        </html>
      `);
      await page.addScriptTag({ path: scriptPaths.react });
      await page.addScriptTag({ path: scriptPaths.reactDom });
    }

    await page.evaluate(
      async ({ body, scenarioDef, harnessSource }) => {
        const install = new Function(
          "compiledBody",
          "scenario",
          `return (${harnessSource})(compiledBody, scenario);`,
        );
        return await install(body, scenarioDef);
      },
      {
        body: compiledBody,
        scenarioDef: scenarioData,
        harnessSource: getBrowserHarnessSource(),
      },
    );

    await page.waitForFunction(() => Boolean(window.__hsScenario), null, { timeout: 5000 });

    await scenario.run(makeScenarioContext(page, tracker.api));
    tracker.close();

    if (scenario.expect?.visibleText !== undefined) {
      tracker.enter("@expect.visibleText");
      const produced = [];
      await validateVisibleText(page, scenario.expect.visibleText, produced);
      errors.push(...tracker.attribute(produced));
    }

    tracker.enter("@serialize");
    results = await page.evaluate(() => window.__hsScenario.getResults());
    const outputSchema = await page.evaluate(() => window.__hsScenario.getOutputSchema());
    errors.push(...tracker.attribute(validateAnnotationResults(results, outputSchema, "serialize")));

    if (scenario.expect?.results !== undefined) {
      tracker.enter("@expect.results");
      errors.push(...tracker.attribute(compareExpectedResults(results, scenario.expect.results)));
    }

    tracker.enter("@round-trip");
    const roundTrip = await validateRoundTrip(page, results, outputSchema);
    parsed = roundTrip.parsed;
    roundTripResults = roundTrip.results;
    errors.push(...tracker.attribute(roundTrip.errors));
  } catch (error) {
    errors.push({ stage: "scenario", message: errorMessage(error), stepKey: tracker.fail() });
  } finally {
    await page.close();
  }

  const snapshot = tracker.snapshot();
  errors.push(...snapshot.errors);

  return {
    name,
    ok: errors.length === 0,
    errors,
    warnings,
    steps: snapshot.steps,
    results,
    parsed,
    roundTripResults,
  };
}

async function loadScenarioModule(path) {
  if (extname(path) !== ".js") {
    throw new Error(`Scenario file must be a .js module, got ${JSON.stringify(path)}.`);
  }
  const url = pathToFileURL(resolve(path));
  url.searchParams.set("t", String(Date.now()));
  let mod;
  try {
    mod = await import(url.href);
  } catch (error) {
    throw new Error(`Could not import scenario module ${path}: ${errorMessage(error)}`);
  }
  if (!Array.isArray(mod.default)) {
    throw new Error("Scenario module must default-export an array of scenario objects.");
  }
  return mod.default;
}

function serializeScenarioForHarness(scenario) {
  const data = {};
  for (const key of [
    "task",
    "params",
    "settings",
    "initialRegions",
    "initialRelations",
    "selectedRegionIds",
    "initialResults",
    "interfaces",
    "readOnly",
  ]) {
    if (scenario[key] !== undefined) data[key] = cloneSerializable(scenario[key]);
  }
  return data;
}

function validateScenarioDefinition(scenario, errors) {
  if (!isPlainObject(scenario)) {
    errors.push({ stage: "scenario-file", message: "Each scenario must be an object." });
    return;
  }
  if (typeof scenario.name !== "string" || scenario.name.length === 0) {
    errors.push({ stage: "scenario-file", message: "Each scenario must define a non-empty `name` string." });
  }
  if (typeof scenario.run !== "function") {
    errors.push({
      stage: "scenario-file",
      message: `Scenario "${scenario.name || "<unnamed>"}" must define an async run(ctx) function.`,
    });
  }
  if (scenario.expect !== undefined && !isPlainObject(scenario.expect)) {
    errors.push({ stage: "scenario-file", message: `Scenario "${scenario.name || "<unnamed>"}" expect must be an object.` });
  }
  if (scenario.steps !== undefined) {
    if (!isPlainObject(scenario.steps)) {
      errors.push({
        stage: "scenario-file",
        message: "Scenario `steps` must be an object mapping step keys to labels, in execution order.",
      });
    } else {
      for (const [key, value] of Object.entries(scenario.steps)) {
        if (key.startsWith("@")) {
          errors.push({
            stage: "scenario-file",
            message: `Step key ${JSON.stringify(key)} is reserved: "@" prefixes the harness phases.`,
          });
        }
        if (typeof value !== "string" && typeof value !== "function") {
          errors.push({
            stage: "scenario-file",
            message: `Step ${JSON.stringify(key)} must be a label string or a function returning one.`,
          });
        } else if (typeof value === "string" && !value.trim()) {
          errors.push({ stage: "scenario-file", message: `Step ${JSON.stringify(key)} must have a non-empty label.` });
        }
      }
    }
  }
  for (const key of ["task", "params", "settings", "initialRegions", "initialRelations", "selectedRegionIds", "initialResults", "interfaces", "readOnly"]) {
    const value = scenario[key];
    if (value !== undefined && !isJsonSerializable(value)) {
      errors.push({
        stage: "scenario-file",
        message: `Scenario "${scenario.name || "<unnamed>"}" field ${JSON.stringify(key)} must be JSON-serializable.`,
      });
    }
  }
}

// --- Step plans -------------------------------------------------------------
//
// Mirrors the in-browser runner in editor-shell (`sandbox/scenario-plan.ts` and
// `sandbox/scenario-runtime.ts`). The two runners ship in different packages and cannot share
// a module, so the semantics below — declaration order is execution order, steps run exactly
// once, harness phases are appended as `@`-prefixed steps — must be kept in sync by hand.

/** Stands in for a runtime value while a step label is rendered ahead of the run. */
function placeholderArgument() {
  const render = () => "…";
  return new Proxy(render, {
    get(_target, key) {
      if (key === Symbol.toPrimitive || key === "toString" || key === "valueOf") return render;
      return placeholderArgument();
    },
    apply: () => placeholderArgument(),
  });
}

function renderStepLabel(key, declaration, args) {
  if (typeof declaration === "string") return declaration || key;
  if (typeof declaration === "function") {
    try {
      const rendered = declaration(...args);
      if (typeof rendered === "string" && rendered) return rendered;
    } catch {
      // A formatter that throws must not fail the step it was only labelling.
    }
  }
  return key;
}

function declaredSteps(scenario) {
  if (!isPlainObject(scenario) || !isPlainObject(scenario.steps)) return {};
  const steps = {};
  for (const [key, value] of Object.entries(scenario.steps)) {
    if (typeof value === "string" || typeof value === "function") steps[key] = value;
  }
  return steps;
}

/** The ordered step list a scenario declares, resolved before anything executes. */
function planScenarioSteps(scenario) {
  const plan = [];
  for (const [key, declaration] of Object.entries(declaredSteps(scenario))) {
    const args = typeof declaration === "function"
      ? Array.from({ length: declaration.length }, () => placeholderArgument())
      : [];
    plan.push({ key, template: renderStepLabel(key, declaration, args), builtin: false });
  }
  const expectation = isPlainObject(scenario) && isPlainObject(scenario.expect) ? scenario.expect : null;
  if (expectation && expectation.visibleText !== undefined) {
    plan.push({ key: "@expect.visibleText", template: "check expected visible text", builtin: true });
  }
  plan.push({ key: "@serialize", template: "serialize annotation results", builtin: true });
  if (expectation && expectation.results !== undefined) {
    plan.push({ key: "@expect.results", template: "compare expected results", builtin: true });
  }
  plan.push({ key: "@round-trip", template: "restore parsed results and re-serialize", builtin: true });
  return plan;
}

function createStepTracker(scenario, plan) {
  const declarations = declaredSteps(scenario);
  const fired = [];
  const now = () => Number(process.hrtime.bigint() / 1000n) / 1000;

  const closeOpen = (failed) => {
    const open = fired[fired.length - 1];
    if (!open || open.endedAt !== undefined) return undefined;
    open.endedAt = now();
    open.failed = failed;
    return open.key;
  };

  const record = (key, label) => {
    closeOpen(false);
    fired.push({ key, label, startedAt: now() });
    return label;
  };

  const target = {};
  for (const [key, declaration] of Object.entries(declarations)) {
    target[key] = (...args) => record(key, renderStepLabel(key, declaration, args));
  }

  const api = new Proxy(target, {
    get(container, key, receiver) {
      if (typeof key === "string" && !(key in container) && !PASSTHROUGH_STEP_KEYS.has(key)) {
        throw new Error(
          `step.${key}() is not declared in this scenario's \`steps\`. Declared steps: ${
            Object.keys(declarations).join(", ") || "none"
          }.`,
        );
      }
      return Reflect.get(container, key, receiver);
    },
  });

  return {
    api,
    enter(key) {
      const entry = plan.find((step) => step.key === key);
      record(key, entry ? entry.template : key);
    },
    close() {
      closeOpen(false);
    },
    fail() {
      return closeOpen(true);
    },
    /** Marks the open phase failed and stamps its key onto the errors it produced. */
    attribute(produced) {
      if (produced.length === 0) return produced;
      const stepKey = closeOpen(true);
      return produced.map((error) => (error.stepKey ? error : { ...error, stepKey }));
    },
    snapshot() {
      closeOpen(false);
      const errors = [];
      const firedByKey = new Map();
      for (const entry of fired) {
        if (firedByKey.has(entry.key)) {
          errors.push({
            stage: "steps",
            message: `Step ${JSON.stringify(entry.key)} ran more than once. Steps must be unconditional and run exactly once.`,
            stepKey: entry.key,
          });
          continue;
        }
        firedByKey.set(entry.key, entry);
      }

      let lastFiredIndex = -1;
      plan.forEach((entry, index) => {
        if (firedByKey.has(entry.key)) lastFiredIndex = index;
      });

      const steps = plan.map((entry, index) => {
        const run = firedByKey.get(entry.key);
        if (!run) {
          return {
            ...entry,
            label: entry.template,
            status: index < lastFiredIndex ? "skipped" : "not-reached",
            durationMs: 0,
          };
        }
        return {
          ...entry,
          label: run.label,
          status: run.failed ? "failed" : "passed",
          durationMs: Math.max(0, (run.endedAt ?? run.startedAt) - run.startedAt),
        };
      });

      const planOrder = new Map(plan.map((entry, index) => [entry.key, index]));
      let previousIndex = -1;
      for (const entry of fired) {
        const index = planOrder.get(entry.key);
        if (index === undefined) continue;
        if (index < previousIndex) {
          errors.push({
            stage: "steps",
            message: `Step ${JSON.stringify(entry.key)} ran out of order. Declaration order in \`steps\` is execution order.`,
            stepKey: entry.key,
          });
        }
        previousIndex = Math.max(previousIndex, index);
      }

      for (const step of steps) {
        if (step.status !== "skipped") continue;
        errors.push({
          stage: "steps",
          message: `Step ${JSON.stringify(step.key)} never ran even though a later step did. Steps must be unconditional.`,
          stepKey: step.key,
        });
      }

      return { steps, errors };
    },
  };
}

function makeScenarioContext(page, step) {
  return {
    page,
    step,
    async getResults() {
      return page.evaluate(() => window.__hsScenario.getResults());
    },
    async parseResults(results) {
      return page.evaluate((serialized) => window.__hsScenario.parseResults(serialized), results);
    },
    async setParsed(parsed) {
      return page.evaluate((nextParsed) => window.__hsScenario.setParsed(nextParsed), parsed);
    },
    async getState() {
      return page.evaluate(() => window.__hsScenario.getState());
    },
    async getOutputSchema() {
      return page.evaluate(() => window.__hsScenario.getOutputSchema());
    },
    async getExport(name) {
      return page.evaluate((exportName) => window.__hsScenario.getExport(exportName), name);
    },
  };
}

async function validateVisibleText(page, visibleText, errors) {
  if (visibleText === undefined) return;
  if (!Array.isArray(visibleText)) {
    errors.push({ stage: "expect", message: "`expect.visibleText` must be an array of strings." });
    return;
  }

  for (const text of visibleText) {
    if (typeof text !== "string") {
      errors.push({ stage: "expect", message: "`expect.visibleText` entries must be strings." });
      continue;
    }
    try {
      await page.getByText(text, { exact: false }).first().waitFor({ state: "visible", timeout: 1000 });
    } catch (error) {
      errors.push({ stage: "expect", message: `Expected visible text not found: ${JSON.stringify(text)}.` });
    }
  }
}

async function validateRoundTrip(page, results, outputSchema) {
  const errors = [];
  let parsed = null;
  let roundTripResults = [];

  try {
    parsed = await page.evaluate((serialized) => window.__hsScenario.parseResults(serialized), results);
  } catch (error) {
    errors.push({ stage: "deserialize", message: `parseResults threw: ${errorMessage(error)}` });
    return { errors, parsed, results: roundTripResults };
  }

  if (!isPlainObject(parsed) || !Array.isArray(parsed.regions)) {
    errors.push({
      stage: "deserialize",
      message: `parseResults must return { regions: [...] } (got ${describe(parsed)}).`,
    });
    return { errors, parsed, results: roundTripResults };
  }

  try {
    await page.evaluate((nextParsed) => window.__hsScenario.setParsed(nextParsed), parsed);
    await page.waitForTimeout(0);
    roundTripResults = await page.evaluate(() => window.__hsScenario.getResults());
  } catch (error) {
    errors.push({ stage: "round-trip", message: `Rerendering parsed regions failed: ${errorMessage(error)}` });
    return { errors, parsed, results: roundTripResults };
  }

  errors.push(...validateAnnotationResults(roundTripResults, outputSchema, "round-trip"));
  if (!deepEqual(stripGeneratedIds(results), stripGeneratedIds(roundTripResults))) {
    errors.push({
      stage: "round-trip",
      message: "getResults(parseResults(getResults(...))) changed the serialized annotation results.",
    });
  }

  return { errors, parsed, results: roundTripResults };
}

function compareExpectedResults(actual, expected) {
  const errors = [];
  if (expected === undefined) return errors;
  if (!Array.isArray(expected)) {
    return [{ stage: "expect", message: "`expect.results` must be an array." }];
  }
  if (!Array.isArray(actual)) {
    return [{ stage: "expect", message: "`getResults` did not return an array, so expected results cannot be compared." }];
  }
  if (actual.length !== expected.length) {
    errors.push({ stage: "expect", message: `Expected ${expected.length} result(s), got ${actual.length}.` });
  }

  for (let index = 0; index < Math.min(actual.length, expected.length); index += 1) {
    const actualResult = actual[index];
    const expectedResult = expected[index];
    if (!isPlainObject(expectedResult)) {
      errors.push({ stage: "expect", message: `expect.results[${index}] must be an object.` });
      continue;
    }
    for (const [key, expectedValue] of Object.entries(expectedResult)) {
      if (!deepEqual(actualResult?.[key], expectedValue)) {
        errors.push({
          stage: "expect",
          message: `Result ${index} field ${JSON.stringify(key)} mismatch. Expected ${stableStringify(expectedValue)}, got ${stableStringify(actualResult?.[key])}.`,
        });
      }
    }
  }

  return errors;
}

function validateAnnotationResults(results, outputSchema, stage) {
  const errors = [];
  if (!Array.isArray(results)) {
    return [{ stage, message: `getResults must return an array of AnnotationResult objects (got ${describe(results)}).` }];
  }

  const properties = isPlainObject(outputSchema?.properties) ? outputSchema.properties : null;
  for (const [index, result] of results.entries()) {
    const prefix = `results[${index}]`;
    if (!isPlainObject(result)) {
      errors.push({ stage, message: `${prefix} must be an object.` });
      continue;
    }
    if (result.id !== undefined && typeof result.id !== "string") {
      errors.push({ stage, message: `${prefix}.id must be a string when present.` });
    }
    for (const key of ["from_name", "to_name", "type"]) {
      if (typeof result[key] !== "string" || result[key].length === 0) {
        errors.push({ stage, message: `${prefix}.${key} must be a non-empty string.` });
      }
    }
    if (!isPlainObject(result.value)) {
      errors.push({ stage, message: `${prefix}.value must be an object.` });
    }
    if (result.origin !== undefined && typeof result.origin !== "string") {
      errors.push({ stage, message: `${prefix}.origin must be a string when present.` });
    }

    if (properties && result.from_name) {
      const fieldDef = properties[result.from_name];
      if (!fieldDef) {
        errors.push({
          stage,
          message: `${prefix}.from_name=${JSON.stringify(result.from_name)} is not declared in outputSchema.properties.`,
        });
      } else {
        errors.push(...validateResultAgainstOutputField(result, fieldDef, prefix, stage));
      }
    }
  }

  return errors;
}

function validateResultAgainstOutputField(result, fieldDef, prefix, stage) {
  const errors = [];
  const fieldType = nonNullJsonType(fieldDef);
  const lsType = fieldDef["x-ls-type"];
  const enumValues = Array.isArray(fieldDef.enum) && fieldDef.enum.length > 0 ? fieldDef.enum : null;
  const itemEnums = Array.isArray(fieldDef.items?.enum) && fieldDef.items.enum.length > 0 ? fieldDef.items.enum : null;
  const usesParamOptions = typeof fieldDef.$param === "string" || typeof fieldDef.items?.$param === "string";

  if (lsType === "rating") {
    if (result.type !== "rating" || typeof result.value?.rating !== "number") {
      errors.push({ stage, message: `${prefix} must be type "rating" with numeric value.rating.` });
    }
    return errors;
  }
  if (lsType === "pairwise") {
    if (result.type !== "pairwise" || typeof result.value?.selected !== "string") {
      errors.push({ stage, message: `${prefix} must be type "pairwise" with string value.selected.` });
    }
    return errors;
  }
  if (lsType === "datetime") {
    if (result.type !== "datetime" || typeof result.value?.datetime !== "string") {
      errors.push({ stage, message: `${prefix} must be type "datetime" with string value.datetime.` });
    }
    return errors;
  }
  if (lsType === "taxonomy") {
    if (result.type !== "taxonomy" || !Array.isArray(result.value?.taxonomy)) {
      errors.push({ stage, message: `${prefix} must be type "taxonomy" with array value.taxonomy.` });
    }
    return errors;
  }
  if (lsType === "ranker") {
    if (result.type !== "ranker" || !isPlainObject(result.value?.ranker)) {
      errors.push({ stage, message: `${prefix} must be type "ranker" with object value.ranker.` });
    }
    return errors;
  }

  if (fieldType === "string" && (enumValues || usesParamOptions)) {
    if (result.type !== "choices") {
      errors.push({ stage, message: `${prefix}.type must be "choices" for string enum output fields.` });
    }
    if (!Array.isArray(result.value?.choices)) {
      errors.push({ stage, message: `${prefix}.value.choices must be an array.` });
    } else if (enumValues) {
      for (const choice of result.value.choices) {
        if (!enumValues.includes(choice)) {
          errors.push({
            stage,
            message: `${prefix}.value.choices contains ${JSON.stringify(choice)}, not present in outputSchema enum.`,
          });
        }
      }
    }
  } else if (fieldType === "string") {
    if (result.type !== "textarea") {
      errors.push({ stage, message: `${prefix}.type must be "textarea" for free-text string output fields.` });
    }
    if (!Array.isArray(result.value?.text)) {
      errors.push({ stage, message: `${prefix}.value.text must be an array.` });
    }
  } else if (fieldType === "number" || fieldType === "integer") {
    if (result.type !== "number") {
      errors.push({ stage, message: `${prefix}.type must be "number" for numeric output fields.` });
    }
    if (typeof result.value?.number !== "number") {
      errors.push({ stage, message: `${prefix}.value.number must be a number.` });
    }
    if (fieldType === "integer" && !Number.isInteger(result.value?.number)) {
      errors.push({ stage, message: `${prefix}.value.number must be an integer.` });
    }
  } else if (fieldType === "boolean") {
    if (result.type !== "choices") {
      errors.push({ stage, message: `${prefix}.type must be "choices" for boolean output fields.` });
    }
    if (!Array.isArray(result.value?.choices)) {
      errors.push({ stage, message: `${prefix}.value.choices must be an array.` });
    }
  } else if (fieldType === "array" && (itemEnums || usesParamOptions)) {
    if (SPATIAL_AND_LABELED_ARRAY_TYPES.has(result.type)) {
      if (!isPlainObject(result.value) && !Array.isArray(result.value)) {
        errors.push({ stage, message: `${prefix}.value must be an object or array for labeled region results.` });
      }
      return errors;
    }
    if (result.type !== "choices") {
      errors.push({ stage, message: `${prefix}.type must be "choices" for enum array output fields.` });
    }
    if (!Array.isArray(result.value?.choices)) {
      errors.push({ stage, message: `${prefix}.value.choices must be an array.` });
    } else if (itemEnums) {
      for (const choice of result.value.choices) {
        if (!itemEnums.includes(choice)) {
          errors.push({
            stage,
            message: `${prefix}.value.choices contains ${JSON.stringify(choice)}, not present in outputSchema items enum.`,
          });
        }
      }
    }
  } else if (fieldType === "array") {
    const itemType = nonNullJsonType(fieldDef.items || {});
    if (itemType === "object" && isPlainObject(result.value)) {
      return errors;
    }
    if (SPATIAL_AND_LABELED_ARRAY_TYPES.has(result.type)) {
      return errors;
    }
    if (result.type !== "labels" && !Array.isArray(result.value)) {
      errors.push({ stage, message: `${prefix} should serialize non-enum array output as labels or an array value.` });
    }
  }

  return errors;
}

function cloneSerializable(value) {
  if (value === undefined) return undefined;
  try {
    return JSON.parse(JSON.stringify(value));
  } catch (error) {
    throw new Error(`Value is not JSON-serializable: ${errorMessage(error)}`);
  }
}

function isJsonSerializable(value) {
  try {
    cloneSerializable(value);
    return true;
  } catch (_error) {
    return false;
  }
}

function compile(source) {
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

function detectScreenComponentRefs(code) {
  if (
    typeof code !== "string" ||
    !code ||
    (!code.includes("InterfaceComponents") &&
      !code.includes("requiredComponents") &&
      !code.includes("@humansignal/interface-components"))
  ) {
    return [];
  }
  const refs = [];
  const seen = new Set();
  const addRef = (raw) => {
    const name = String(raw || "").trim();
    if (!/^[A-Za-z_$][\w$]*$/.test(name) || PROXY_BUILTINS.has(name) || seen.has(name)) return;
    seen.add(name);
    refs.push(name);
  };
  const addDestructured = (block) => {
    for (const part of String(block || "").split(",")) {
      const key = part.split(":")[0].split("=")[0].trim();
      if (!key || key.startsWith("...")) continue;
      addRef(key);
    }
  };

  let m;
  const dotRe = /\bInterfaceComponents\s*\??\.\s*([A-Za-z_$][\w$]*)/g;
  while ((m = dotRe.exec(code)) !== null) addRef(m[1]);
  const bracketRe = /\bInterfaceComponents\s*\[\s*["']([A-Za-z_$][\w$]*)["']\s*\]/g;
  while ((m = bracketRe.exec(code)) !== null) addRef(m[1]);
  const destructureRe = /\{([^{}]*)\}\s*=\s*(?:window\s*\.\s*)?InterfaceComponents\b(?!\s*[.[])/g;
  while ((m = destructureRe.exec(code)) !== null) addDestructured(m[1]);
  const requireRe = /\{([^{}]*)\}\s*=\s*require\(\s*["']@humansignal\/interface-components["']\s*\)/g;
  while ((m = requireRe.exec(code)) !== null) addDestructured(m[1]);
  const loadRe = /\bInterfaceComponents\s*\.\s*(?:load|isLoaded|getLoaded)\(\s*["']([A-Za-z_$][\w$]*)["']/g;
  while ((m = loadRe.exec(code)) !== null) addRef(m[1]);
  const requiredRe = /\brequiredComponents\s*[:=]\s*\[([^\]]*)\]/g;
  while ((m = requiredRe.exec(code)) !== null) {
    const strRe = /["']([A-Za-z_$][\w$]*)["']/g;
    let sm;
    while ((sm = strRe.exec(m[1])) !== null) addRef(sm[1]);
  }
  return refs;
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

function getScriptPaths() {
  const validatorDir = dirname(fileURLToPath(import.meta.url));
  return {
    react: join(validatorDir, "node_modules", "react", "umd", "react.development.js"),
    reactDom: join(validatorDir, "node_modules", "react-dom", "umd", "react-dom.development.js"),
  };
}

function getBrowserHarnessSource() {
  return String(async function installScenarioHarness(compiledBody, scenario) {
  function getField(obj, path) {
    if (!obj || typeof obj !== "object" || !path) return undefined;
    return String(path)
      .split(".")
      .reduce((value, key) => (value && typeof value === "object" ? value[key] : undefined), obj);
  }

  function clone(value) {
    if (value === undefined) return undefined;
    return JSON.parse(JSON.stringify(value));
  }

  if (!window.React || !window.ReactDOM) {
    throw new Error("React and ReactDOM must be loaded before installing the scenario harness.");
  }

  window.__HS_SCREEN_PARAMS__ = clone(scenario.params) || {};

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
    compiledBody,
  );

  const mockEditorDeps = {
    audioDecoder: {
      WasmStreamingDecoder: class MockWasmStreamingDecoder {
        constructor(src) {
          this.src = src;
          this.sampleRate = 44100;
          this.channelCount = 2; // Multi-channel support
          this.duration = 100;
          this.chunks = Array.from({ length: 2 }).map(() => new Proxy([], { get: () => new Float32Array() }));
        }
        init() { return Promise.resolve(); }
        decode() { return Promise.resolve(); }
        setVisibleRange() {}
        on() {}
        off() {}
        dispose() {}
      }
    }
  };

  const editorUi = window.EditorUI || window.__editorUIExports || {};
  const editorDeps = { ...mockEditorDeps, ...(window.EditorDeps || {}) };
  const interfaceComponents = window.InterfaceComponents || {};

  const mod = factory(
    window.React,
    window.React.useState,
    window.React.useRef,
    window.React.useEffect,
    window.React.useCallback,
    window.React.useMemo,
    getField,
    editorUi,
    editorDeps,
    interfaceComponents,
  );

  if (!mod || typeof mod !== "object") {
    throw new Error("Interface module did not return an object.");
  }
  if (typeof mod.default !== "function") {
    throw new Error("Interface module is missing a default function component.");
  }
  if (typeof mod.getResults !== "function") {
    throw new Error("Interface module must export getResults for scenario validation.");
  }
  if (typeof mod.parseResults !== "function") {
    throw new Error("Interface module must export parseResults for scenario validation.");
  }

  if (Array.isArray(mod.requiredComponents) && typeof window.InterfaceComponents?.load === "function") {
    await Promise.all(
      mod.requiredComponents.map((entry) =>
        Promise.resolve(window.InterfaceComponents.load(String(entry))).catch(() => null),
      ),
    );
  }

  let regions = clone(scenario.initialRegions) || [];
  let relations = clone(scenario.initialRelations) || [];
  let selectedRegionIds = new Set(scenario.selectedRegionIds || []);
  let mutationRevision = 0;
  let validationStatus = { valid: true, errors: [] };

  let rootElement = document.getElementById("root");
  if (!rootElement) {
    const hostContainer = document.getElementById("shell-root") || document.body;
    rootElement = document.createElement("div");
    rootElement.id = "root";
    rootElement.style.cssText = "width:100%;height:100%;display:flex;flex-direction:column;";
    hostContainer.appendChild(rootElement);
  }
  const root =
    typeof window.ReactDOM.createRoot === "function"
      ? window.ReactDOM.createRoot(rootElement)
      : {
          render(element) {
            window.ReactDOM.render(element, rootElement);
          },
        };

  // Minimal PDF.js stub so PDF OCR screens can mount canvas overlays in the harness.
  if (!window.pdfjsLib) {
    window.pdfjsLib = {
      getDocument() {
        const page = {
          getViewport({ scale = 1, rotation = 0 } = {}) {
            const swapped = rotation === 90 || rotation === 270;
            const width = (swapped ? 600 : 800) * scale;
            const height = (swapped ? 800 : 1000) * scale;
            return { width, height };
          },
          getTextContent() {
            return Promise.resolve({ items: [] });
          },
          render({ canvasContext, viewport }) {
            if (canvasContext && viewport) {
              canvasContext.fillStyle = "#ffffff";
              canvasContext.fillRect(0, 0, viewport.width, viewport.height);
            }
            return { promise: Promise.resolve(), cancel() {} };
          },
        };
        return {
          promise: Promise.resolve({
            numPages: 1,
            getPage() {
              return Promise.resolve(page);
            },
          }),
        };
      },
    };
  }

  function replaceRegion(id, patch) {
    regions = regions.map((region) => (region.id === id ? { ...region, ...patch } : region));
  }

  function visibleRegionsFrom(allRegions) {
    return (allRegions || []).filter((region) => region && region.hidden !== true);
  }

  function render() {
    const visibleRegions = visibleRegionsFrom(regions);
    const props = {
      task: clone(scenario.task) || { id: "scenario-task", data: {} },
      regions,
      visibleRegions,
      relations,
      selectedRegionIds,
      readOnly: Boolean(scenario.readOnly),
      params: clone(scenario.params) || {},
      settings: clone(scenario.settings) || {},
      interfaces: new Set(scenario.interfaces || []),
      initialResults: clone(scenario.initialResults) || [],
      mutationRevision,
      setRegions(nextRegions) {
        const resolved = typeof nextRegions === "function" ? nextRegions(clone(regions)) : nextRegions;
        regions = Array.isArray(resolved) ? clone(resolved) : [];
        selectedRegionIds = new Set(
          regions
            .filter((region) => region && region.selected && typeof region.id === "string")
            .map((region) => region.id),
        );
        mutationRevision += 1;
        render();
      },
      setRelations(nextRelations) {
        const resolved = typeof nextRelations === "function" ? nextRelations(clone(relations)) : nextRelations;
        relations = Array.isArray(resolved) ? clone(resolved) : [];
        mutationRevision += 1;
        render();
      },
      addRegion(region) {
        const nextRegion = { ...clone(region), id: region?.id || `region-${Date.now()}-${regions.length}` };
        regions = [...regions, nextRegion];
        if (nextRegion.selected) selectedRegionIds = new Set([nextRegion.id]);
        mutationRevision += 1;
        render();
        return nextRegion;
      },
      updateRegion(id, patch) {
        replaceRegion(id, clone(patch) || {});
        mutationRevision += 1;
        render();
      },
      updateRegions(patches) {
        if (Array.isArray(patches)) {
          for (const item of patches) {
            if (item && item.id) replaceRegion(item.id, clone(item.patch ?? item) || {});
          }
        } else if (patches && typeof patches === "object") {
          for (const [id, patch] of Object.entries(patches)) {
            replaceRegion(id, clone(patch) || {});
          }
        }
        mutationRevision += 1;
        render();
      },
      deleteRegion(id) {
        regions = regions.filter((region) => region.id !== id);
        selectedRegionIds.delete(id);
        selectedRegionIds = new Set(selectedRegionIds);
        mutationRevision += 1;
        render();
      },
      applyRegionTransaction(tx) {
        if (!tx || typeof tx !== "object") return;
        if (Array.isArray(tx.delete) && tx.delete.length > 0) {
          const delSet = new Set(tx.delete);
          regions = regions.filter((region) => !delSet.has(region.id));
          for (const id of delSet) selectedRegionIds.delete(id);
          selectedRegionIds = new Set(selectedRegionIds);
        }
        if (Array.isArray(tx.update)) {
          for (const item of tx.update) {
            if (item && item.id) replaceRegion(item.id, clone(item.patch ?? item) || {});
          }
        }
        if (Array.isArray(tx.add)) {
          for (const region of tx.add) {
            const nextRegion = { ...clone(region), id: region?.id || `region-${Date.now()}-${regions.length}` };
            regions = [...regions, nextRegion];
          }
        }
        mutationRevision += 1;
        render();
      },
      selectRegion(id, opts) {
        if (opts && opts.additive && id) {
          const next = new Set(selectedRegionIds);
          if (next.has(id)) next.delete(id);
          else next.add(id);
          selectedRegionIds = next;
        } else {
          selectedRegionIds = id ? new Set([id]) : new Set();
        }
        regions = regions.map((region) => ({ ...region, selected: selectedRegionIds.has(region.id) }));
        render();
      },
      selectRegions(ids) {
        selectedRegionIds = new Set(Array.isArray(ids) ? ids.filter(Boolean) : []);
        regions = regions.map((region) => ({ ...region, selected: selectedRegionIds.has(region.id) }));
        render();
      },
      onValidationChange(nextValidation) {
        if (nextValidation && typeof nextValidation === "object") {
          validationStatus = clone(nextValidation);
        }
      },
      setRelationLinkingSource() {},
      addRelation(relation) {
        const nextRelation = { ...clone(relation), id: relation?.id || `relation-${Date.now()}` };
        relations = [...relations, nextRelation];
        render();
        return nextRelation;
      },
      deleteRelation(id) {
        relations = relations.filter((relation) => relation.id !== id);
        render();
      },
      rotateRelationDirection(id) {
        relations = relations.map((relation) => {
          if (relation.id !== id) return relation;
          return { ...relation, direction: relation.direction === "right" ? "left" : "right" };
        });
        render();
      },
      toggleRegionVisibility(id) {
        replaceRegion(id, { hidden: !regions.find((region) => region.id === id)?.hidden });
        render();
      },
      toggleRegionLock(id) {
        replaceRegion(id, { locked: !regions.find((region) => region.id === id)?.locked });
        render();
      },
    };

    if (window.ReactDOM.flushSync) {
      window.ReactDOM.flushSync(() => root.render(window.React.createElement(mod.default, props)));
    } else {
      root.render(window.React.createElement(mod.default, props));
    }
  }

  window.__hsScenario = {
    getState() {
      return clone({
        regions,
        relations,
        selectedRegionIds: Array.from(selectedRegionIds),
      });
    },
    getResults() {
      return clone(mod.getResults(regions, relations, { params: clone(scenario.params) || {} }));
    },
    parseResults(results) {
      return clone(mod.parseResults(clone(results), { params: clone(scenario.params) || {} }));
    },
    getValidation() {
      return clone(validationStatus);
    },
    setParsed(parsed) {
      const nextParsed = clone(parsed) || {};
      regions = Array.isArray(nextParsed.regions) ? nextParsed.regions : [];
      relations = Array.isArray(nextParsed.relations) ? nextParsed.relations : [];
      // Preserve selection across hide/show transitions unless the caller overrides it.
      if (Array.isArray(nextParsed.selectedRegionIds)) {
        selectedRegionIds = new Set(nextParsed.selectedRegionIds.filter((id) => typeof id === "string"));
      } else {
        selectedRegionIds = new Set(
          Array.from(selectedRegionIds).filter((id) => regions.some((region) => region && region.id === id)),
        );
      }
      render();
      return this.getState();
    },
    getOutputSchema() {
      return clone(mod.outputSchema || null);
    },
    getExport(name) {
      return clone(mod[name]);
    },
    getExports() {
      return Object.keys(mod);
    },
  };

  render();
  return window.__hsScenario.getExports();
  });
}

function nonNullJsonType(fieldDef) {
  const type = fieldDef?.type ?? "string";
  if (Array.isArray(type)) return type.find((entry) => entry !== "null") || "string";
  return type;
}

function stripGeneratedIds(value) {
  if (Array.isArray(value)) return value.map(stripGeneratedIds);
  if (isPlainObject(value)) {
    return Object.fromEntries(
      Object.entries(value)
        .filter(([key]) => key !== "id")
        .map(([key, entry]) => [key, stripGeneratedIds(entry)])
        .sort(([left], [right]) => left.localeCompare(right)),
    );
  }
  return value;
}

function deepEqual(left, right) {
  return stableStringify(left) === stableStringify(right);
}

function stableStringify(value) {
  return JSON.stringify(stable(value));
}

function stable(value) {
  if (Array.isArray(value)) return value.map(stable);
  if (isPlainObject(value)) {
    return Object.fromEntries(Object.entries(value).sort(([left], [right]) => left.localeCompare(right)).map(([key, entry]) => [key, stable(entry)]));
  }
  return value;
}

function isPlainObject(value) {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function describe(value) {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value;
}

function errorMessage(error) {
  return error instanceof Error ? error.message : String(error);
}
