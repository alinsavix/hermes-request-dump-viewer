import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";

// Dashboard-only releases have no Desktop source or bundle. Once any part is
// present, require the complete build, including the checked-in output.
const inputs = ["desktop/plugin.js", "ui/build.mjs", "ui/desktop.mjs", "ui/desktop.css"];
if (inputs.some(existsSync)) {
  execFileSync(process.execPath, ["ui/build.mjs", "--check"], { stdio: "inherit" });
} else {
  console.log("Dashboard-only checkout: no Desktop bundle to verify.");
}
