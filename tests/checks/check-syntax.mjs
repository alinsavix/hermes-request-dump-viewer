import { execFileSync } from "node:child_process";

// Node parses only the first file passed to --check. pre-commit passes batches.
for (const file of process.argv.slice(2)) {
  execFileSync(process.execPath, ["--check", "--", file], { stdio: "inherit" });
}
