// Offline fixtures exercise the static check, not React or the Desktop runtime.
import assert from "node:assert/strict";
import { test } from "node:test";
import { check } from "./checks/check-hermes-sdk.mjs";

const plugin = `import * as sdk from '@hermes/plugin-sdk';
  const {host, useValue} = sdk; sdk.gatewayActivationEpoch?.(); sdk.ROUTES_AREA;
  host.state.profile.get(); host.state.connectionId || host.state.profile; ctx.rest('/dumps'); ctx.files.writeText(); ctx.os.writeClipboard();`;
const sdk = `export const host = { state: {profile: atom} };
  export { useStore as useValue } from 'atoms'; export {ROUTES_AREA} from './areas';`;
const context = `export interface PluginContext {rest: unknown; files: PluginFiles; os: PluginOs}
  export interface PluginOs {writeClipboard: unknown}`;
const files = `export interface PluginFiles {writeText: unknown}`;

test("namespace access, aliases, context and optional exports", () => {
  check(plugin, sdk, context, files);
  for (const name of ["useValue", "ROUTES_AREA", "profile"]) {
    assert.throws(
      () => check(plugin, sdk.replace(name, name + "Removed"), context, files),
      new RegExp(name),
    );
  }
  assert.throws(
    () => check(plugin, sdk, context.replace("rest:", "other:"), files),
    /rest/,
  );
  assert.throws(
    () => check(plugin, sdk, context, files.replace("writeText", "other")),
    /writeText/,
  );
  assert.throws(
    () => check(plugin, sdk, context.replace("writeClipboard", "other"), files),
    /writeClipboard/,
  );
});
