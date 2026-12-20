// Source compatibility, not a Desktop emulation. Parse the SDK at the selected
// ref without installing its dependencies, running its code, or contacting a gateway.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import ts from "typescript";

function parse(name, source) {
  const file = ts.createSourceFile(name, source, ts.ScriptTarget.Latest, true);
  assert.equal(file.parseDiagnostics.length, 0, `Could not parse ${name}`);
  return file;
}

export function check(plugin, index, context, files) {
  const sdk = parse("index.ts", index);
  const declarations = [parse("plugin.ts", context), parse("plugin-files.ts", files)];
  const names = new Set();
  let host;
  for (const stmt of sdk.statements) {
    if (
      ts.isExportDeclaration(stmt) &&
      !stmt.isTypeOnly &&
      stmt.exportClause &&
      ts.isNamedExports(stmt.exportClause)
    ) {
      for (const item of stmt.exportClause.elements) if (!item.isTypeOnly) names.add(item.name.text);
    } else if (stmt.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)) {
      if (ts.isFunctionDeclaration(stmt) || ts.isClassDeclaration(stmt)) names.add(stmt.name?.text);
      if (ts.isVariableStatement(stmt))
        for (const decl of stmt.declarationList.declarations) {
          names.add(decl.name.text);
          if (decl.name.text === "host") host = decl.initializer;
        }
    }
  }
  const members = (list) => new Set(list?.map((prop) => prop.name?.text));
  const fields = (name) =>
    members(
      declarations
        .flatMap((file) => file.statements)
        .find((stmt) => ts.isInterfaceDeclaration(stmt) && stmt.name.text === name)?.members,
    );
  const surfaces = new Map([
    ["sdk", names],
    ["host", members(host?.properties)],
    [
      "host.state",
      members(host?.properties?.find((p) => p.name?.text === "state")?.initializer?.properties),
    ],
    ["ctx", fields("PluginContext")],
    ["ctx.files", fields("PluginFiles")],
    ["ctx.os", fields("PluginOs")],
  ]);
  const required = new Set();
  function requireName(owner, name) {
    if (!surfaces.has(owner)) return;
    assert.ok(surfaces.get(owner).has(name), `Missing Hermes API: ${owner}.${name}`);
    required.add(`${owner}.${name}`);
  }
  // The shipped plugin uses a namespace import, destructuring and optional calls.
  function visit(node) {
    if (ts.isVariableDeclaration(node) && ts.isObjectBindingPattern(node.name) && node.initializer) {
      for (const e of node.name.elements)
        requireName(node.initializer.getText(), (e.propertyName ?? e.name).text);
    }
    if (ts.isPropertyAccessExpression(node) && !node.questionDotToken && !node.parent.questionDotToken) {
      const parent = node.parent;
      const fallback =
        ts.isBinaryExpression(parent) &&
        parent.left === node &&
        [ts.SyntaxKind.BarBarToken, ts.SyntaxKind.QuestionQuestionToken].includes(
          parent.operatorToken.kind,
        );
      if (!fallback) requireName(node.expression.getText(), node.name.text);
    }
    ts.forEachChild(node, visit);
  }
  visit(parse("plugin.js", plugin));
  assert.ok(
    required.has("sdk.host") && required.has("ctx.rest"),
    "Plugin access pattern changed; update the SDK check",
  );
  return [...required].sort();
}

if (import.meta.main) {
  const read = (path) => readFileSync(path, "utf8");
  const desktop = join(process.argv[2], "apps/desktop/src");
  const required = check(
    read("desktop/plugin.js"),
    read(join(desktop, "sdk/index.ts")),
    read(join(desktop, "contrib/plugin.ts")),
    read(join(desktop, "contrib/plugin-files.ts")),
  );
  console.log("Hermes source check passed:", required.join(", "));
}
