const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { registerHooks } = require("node:module");
const { React, meta, payload, row, message, deferred } = require("./app-harness.cjs");
const { createRoot } = require("react-dom/client");
const { JSDOM } = require("jsdom");
const { QueryClient, QueryClientProvider } = require("@tanstack/react-query");
const entry = path.resolve(__dirname, "../../desktop/plugin.js");
const atom = (value) => ({
  get: () => value,
  set: (next) => {
    value = next;
  },
});
const profile = atom("default"),
  connectionId = atom("local");
const navigated = [];
global.desktopHost = {
  state: { profile, connectionId, gateway: atom("open") },
  navigate: (p) => navigated.push(p),
  notify() {},
};
registerHooks({
  resolve(id, context, next) {
    if (id !== "@hermes/plugin-sdk") return next(id, context);
    return {
      shortCircuit: true,
      url:
        "data:text/javascript," +
        encodeURIComponent(`
    export const host = globalThis.desktopHost, useValue = atom => atom.get(),
      ROUTES_AREA = 'routes', SIDEBAR_NAV_AREA = 'nav', PALETTE_AREA = 'palette',
      gatewayActivationEpoch = () => 1, useQuery = globalThis.queryHook, useQueryClient = globalThis.clientHook;`),
    };
  },
});
global.clientHook = require("@tanstack/react-query").useQueryClient;
global.queryHook = require("@tanstack/react-query").useQuery;
const before = { ...meta, file: "request_dump_before.json", sequence: 1, estimated_tokens: 50 };
const current = {
  ...meta,
  preview: "Inspect the moon",
  request_count: 2,
  estimated_tokens: 100,
  token_delta: 50,
  context_compressed: true,
};
const call = { id: "read", function: { name: "read_file", arguments: '{"path":"src/orbit.py"}' } };
const detail = {
  meta: current,
  messages: [
    message("Inspect the moon"),
    { role: "assistant", content: "One orbit." },
    { role: "assistant", tool_calls: [call] },
    {
      role: "tool",
      name: "read_file",
      _tool_call: call,
      content: '{"status":"ok","duration_seconds":0.12}',
      persisted_at: 101,
    },
    {
      role: "tool",
      name: "terminal",
      content: '{"exit_code":1,"duration_seconds":0.4,"output":"fail"}',
    },
  ],
  tools: [{ function: { name: "read_file", description: "Read a file" } }],
  request: { body_options: { model: "not-for-overview" } },
  analysis: {
    composition: {
      total_characters: 400,
      estimated_tokens: 100,
      parts: [
        {
          key: "history",
          label: "Conversation history",
          characters: 400,
          estimated_tokens: 100,
          message_indices: [0, 1],
        },
      ],
    },
    prompt_sections: [
      { id: "a", title: "Skills", content: "Section body", characters: 24, estimated_tokens: 6 },
    ],
    orphan_tool_results: [{ message_index: 4 }],
  },
};
async function mount(t, override = () => {}) {
  assert.ok(fs.existsSync(entry), "unified Desktop entry point");
  profile.set("default");
  connectionId.set("local");
  const dom = new JSDOM('<div id="root"></div>', { pretendToBeVisual: true });
  global.window = dom.window;
  global.document = window.document;
  global.IS_REACT_ACT_ENVIRONMENT = true;
  window.HTMLElement.prototype.scrollIntoView = function () {};
  const plugin = (await import(require("node:url").pathToFileURL(entry))).default;
  assert.equal(plugin.id, "request-dump-viewer");
  const areas = {},
    requests = [],
    copied = [],
    writes = [];
  const ctx = {
    register(value) {
      areas[value.area] = value;
    },
    os: {
      writeClipboard: async (s) => {
        copied.push(s);
        return true;
      },
    },
    files: {
      requestFolder: async () => ({ ok: true, folder: { id: "chosen" } }),
      writeText: async (...args) => {
        writes.push(args);
        return { ok: true };
      },
    },
    async rest(url, opts) {
      requests.push([url, opts]);
      const custom = override(url, opts);
      if (custom !== undefined) return custom;
      if (opts?.method) throw Error("unexpected mutation");
      if (url === "/dumps") return { items: [current], dump_count: 2 };
      if (url === "/capture") return { enabled: false, source: "control_file" };
      if (url === "/sessions/fixture/timeline") return { items: [before, current] };
      if (url === "/sessions/fixture/outcome") return { found: true, content: "Final answer" };
      if (url.endsWith("/diff")) return payload([row("new", message("new item"))]);
      if (url === "/dumps/" + current.file) return detail;
      if (url === "/dumps/" + before.file) return { ...detail, meta: before };
      throw Error("unexpected read: " + url);
    },
  };
  plugin.register(ctx);
  assert.equal(areas.nav.data.label, "Request Dumps");
  areas.palette.data.run();
  assert.equal(navigated.at(-1), areas.routes.data.path);
  assert.equal(areas.nav.data.path, areas.routes.data.path);
  const root = createRoot(document.querySelector("#root")),
    client = new QueryClient();
  const settle = async (fn) => {
    await React.act(async () => {
      fn?.();
    });
    for (let i = 0; i < 4; i++) await React.act(async () => new Promise((r) => setTimeout(r, 4)));
  };
  const render = () =>
    settle(() =>
      root.render(React.createElement(QueryClientProvider, { client }, areas.routes.render())),
    );
  t.after(async () => {
    await React.act(async () => root.unmount());
    client.clear();
    dom.window.close();
  });
  await render();
  const btn = (pattern) =>
    [...document.querySelectorAll("button")].find((b) =>
      pattern.test(b.getAttribute("aria-label") || b.textContent),
    );
  const click = (pattern) =>
    settle(() => {
      const b = btn(pattern);
      assert.ok(b, String(pattern));
      b.click();
    });
  return { btn, click, requests, copied, writes, render, settle, body: () => document.body.textContent };
}
test("Desktop route uses scoped reads and a summary with direct drill-down", async (t) => {
  const a = await mount(t);
  assert.match(a.body(), /Inspect the moon/);
  assert.match(a.body(), /100/);
  assert.match(a.body(), /400/);
  assert.match(a.body(), /orphan/i);
  assert.match(a.body(), /Context compressed/);
  assert.doesNotMatch(a.body(), /not-for-overview|Section body/);
  await a.click(/Skills/);
  assert.match(document.querySelector("details[open]").textContent, /Section body/);
  await a.click(/^Overview/);
  await a.click(/read_file/);
  assert.match(document.querySelector("details[open]").textContent, /Read a file/);
  await a.click(/^Overview/);
  await a.click(/Conversation history/);
  assert.match(document.querySelector("details[open]").textContent, /Inspect the moon/);
});

test("collapsed messages identify targets, outcomes and timing; diff jumps to the previous request", async (t) => {
  const a = await mount(t);
  await a.click(/^Messages/);
  const summaries = [...document.querySelectorAll(".rdv-message > summary")].map(
    (node) => node.textContent,
  );
  assert.match(summaries[0] || "", /Inspect the moon/);
  assert.match(summaries[1], /assistant.*One orbit/);
  for (const i of [2, 3]) assert.match(summaries[i], /read_file\(src\/orbit.py\)/);
  assert.match(summaries[3], /ok.*120 ms.*1970/);
  assert.match(summaries[4], /failure.*4 bytes.*400 ms/);
  assert.match(summaries[5], /session outcome.*Final answer/);
  await a.click(/Expand all/);
  await a.click(/Copy message/);
  assert.deepEqual(JSON.parse(a.copied.at(-1)), detail.messages[0]);
  await a.click(/Collapse all/);
  assert.equal(document.querySelectorAll(".rdv-message[open]").length, 0);
  await a.click(/^Diff/);
  assert.match(a.body(), /new item/);
  await a.click(/^request #1$/);
  assert.ok(a.requests.some(([u]) => u === "/dumps/" + before.file));
  await a.click(/^Next request/);
  assert.equal(a.btn(/^Diff/).getAttribute("aria-pressed"), "true");
  await a.click(/^Details/);
  assert.match(a.body(), /not-for-overview/);
});

test("no capture, deletion or raw fetch before confirmation; exports use a chosen folder", async (t) => {
  let enabled = false,
    deleted = false;
  const a = await mount(t, (url, opts) => {
    if (url === "/capture") {
      if (opts?.method === "PUT") enabled = opts.body.enabled;
      return { enabled, source: "control_file" };
    }
    if (url === "/dumps" && opts?.method === "DELETE") {
      deleted = true;
      return { deleted: 2, failed: 0 };
    }
    if (url === "/dumps" && deleted) return { items: [], dump_count: 0 };
    if (url.endsWith("/raw")) return { raw: "example" };
  });
  for (const pattern of [/Capture: off/, /Delete all dumps/, /Export raw/]) {
    await a.click(pattern);
    assert.ok(document.querySelector('[role="alertdialog"]'));
    await a.click(/^Cancel$/);
  }
  assert.ok(!a.requests.some(([url, opts]) => opts?.method || url.endsWith("/raw")));
  assert.equal(a.writes.length, 0);
  await a.click(/Capture: off/);
  await a.click(/^Start capture$/);
  assert.equal(enabled, true);
  await a.click(/Capture: on/);
  assert.equal(enabled, false);
  await a.click(/Export redacted/);
  await a.click(/Export raw/);
  await a.click(/^Save unredacted JSON$/);
  assert.deepEqual(
    a.writes.map((w) => [w[0], w[1], w[3]]),
    [
      ["chosen", "request_dump_after-redacted.json", { exclusive: true }],
      ["chosen", meta.file, { exclusive: true }],
    ],
  );
  assert.deepEqual(JSON.parse(a.writes[1][2]), { raw: "example" });
  await a.click(/Delete all dumps/);
  await a.click(/^Delete permanently$/);
  assert.equal(deleted, true);
  assert.match(a.body(), /No request dumps/);
});

for (const readable of [true, false]) {
  test(`lost capture PUT response shows ${readable ? "verified on" : "unknown with a warning"}`, async (t) => {
    let enabled = false;
    const a = await mount(t, (url, opts) => {
      if (url !== "/capture") return;
      if (opts?.method === "PUT") {
        enabled = opts.body.enabled;
        throw Error("Response lost");
      }
      if (enabled && !readable) throw Error("Offline");
      return { enabled, source: "control_file" };
    });
    await a.click(/Capture: off/);
    await a.click(/^Start capture$/);
    assert.equal(enabled, true);
    assert.ok(a.btn(readable ? /Capture: on/ : /Capture: unknown/));
    if (!readable) assert.match(a.body(), /Capture status unavailable/);
  });
}

test("connection change discards pending data and confirmation for the same filename", async (t) => {
  const old = deferred();
  const a = await mount(t, (url) => {
    if (url === "/dumps/" + meta.file)
      return connectionId.get() === "local"
        ? old.promise
        : { ...detail, meta: { ...current, model: "new agent model" } };
  });
  await a.click(/Delete all dumps/);
  connectionId.set("elsewhere");
  await a.render();
  await a.settle(() => old.resolve({ ...detail, meta: { ...current, model: "private old model" } }));
  assert.match(a.body(), /new agent model/);
  assert.doesNotMatch(a.body(), /private old model|Delete permanently/);
});

test("backend failure can be retried and session filtering doesn't change selection", async (t) => {
  let fail = true;
  const a = await mount(t, (url) => {
    if (url === "/dumps" && fail) throw Error("offline");
  });
  assert.match(a.body(), /backend/i);
  fail = false;
  await a.click(/^Refresh/);
  const input = document.querySelector('input[aria-label="Filter sessions"]');
  await a.settle(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(input, "other");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  assert.match(a.body(), /No matching sessions/);
  assert.match(a.body(), /Request composition/);
});

test("collapsed headers show terminal commands and plain text from provider content blocks", async (t) => {
  const command = {
    id: "cmd",
    function: { name: "terminal", arguments: JSON.stringify({ command: "pytest tests/orbit.py" }) },
  };
  const a = await mount(t, (url) =>
    url === "/dumps/" + meta.file
      ? {
          ...detail,
          messages: [
            message([{ type: "input_text", text: "Test the orbit." }]),
            { role: "assistant", content: "", tool_calls: [command] },
            {
              role: "tool",
              name: "terminal",
              _tool_call: command,
              content: '{"exit_code":0,"duration_seconds":1.5}',
            },
          ],
        }
      : undefined,
  );
  await a.click(/^Messages/);
  const previews = [...document.querySelectorAll(".rdv-message-preview")].map((el) => el.textContent);
  assert.equal(previews[0], "Test the orbit.");
  assert.match(previews[1], /pytest tests\/orbit.py/);
  assert.match(previews[2], /pytest tests\/orbit.py.*success.*1.50 s/);
});

test("a folded top-level system prompt is labelled in Messages", async (t) => {
  const a = await mount(t, (url) =>
    url === "/dumps/" + meta.file
      ? {
          ...detail,
          messages: [{ role: "system", content: "Persona.", _request_field: "system" }, message("Hi")],
        }
      : undefined,
  );
  await a.click(/^Messages/);
  assert.match(messageRow(0).textContent, /Top-level system/);
  assert.doesNotMatch(messageRow(1).textContent, /Top-level system/);
});

test("a message after context compression is highlighted in Messages", async (t) => {
  const a = await mount(t, (url) =>
    url === "/dumps/" + meta.file
      ? {
          ...detail,
          messages: [
            message("Before"),
            { ...message("Summary of earlier turns"), context_compressed: true },
          ],
        }
      : undefined,
  );
  await a.click(/^Messages/);
  assert.ok(messageRow(1).classList.contains("compressed"));
  assert.match(messageRow(1).querySelector(".rdv-compressed").textContent, /Context compressed/);
  assert.ok(!messageRow(0).classList.contains("compressed"));
  assert.equal(messageRow(0).querySelector(".rdv-compressed"), null);
});

test("an empty agent does not offer an inert session list or deletion", async (t) => {
  const a = await mount(t, (url) => (url === "/dumps" ? { items: [], dump_count: 0 } : undefined));
  assert.match(a.body(), /No request dumps yet/);
  assert.ok(!a.btn(/^Sessions$/) || a.btn(/^Sessions$/).disabled);
  assert.ok(a.btn(/Delete all dumps/).disabled);
  assert.ok(!a.btn(/Capture: off/).disabled);
});

const messageRow = (i) => document.querySelector(`.rdv-message[data-index="${i}"]`);
const openMessage = (a, i) => a.settle(() => messageRow(i).querySelector("summary").click());
const withMessages = (t, messages) =>
  mount(t, (url) => (url === "/dumps/" + meta.file ? { ...detail, messages } : undefined));

test("one click shows a single call's arguments and distinct message/argument copy controls", async (t) => {
  const a = await mount(t);
  await a.click(/^Messages/);
  await openMessage(a, 2);
  const body = messageRow(2).querySelector(".rdv-message-body");
  assert.equal(body.querySelectorAll("details").length, 0, "no inner disclosure for one operation");
  assert.match(body.textContent, /src\/orbit.py/);
  for (const [label, expected] of [
    ["Copy JSONPath", "$.messages[2]"],
    ["Copy arguments", call.function.arguments],
    ["Copy argument path", "$.messages[2].tool_calls[0].function.arguments"],
  ]) {
    await a.settle(() =>
      [...body.querySelectorAll("button")].find((b) => b.textContent === label).click(),
    );
    assert.equal(a.copied.at(-1), expected);
  }
});

test("turns start at each prompt; filtered results keep call details without a backlink", async (t) => {
  const cmd = { call_id: "run", name: "terminal", arguments: '{"command":"pytest orbit.py"}' };
  const a = await withMessages(t, [
    { role: "system", content: "Policy" },
    message("First prompt"),
    { role: "reasoning", content: "checking" },
    { role: "assistant", tool_calls: [call, cmd] },
    { role: "tool", tool_call_id: "run", content: "unique-result" },
    { role: "tool", tool_call_id: "read", content: "contents" },
    { role: "assistant", content: "done" },
    message("Second prompt"),
    { role: "assistant", content: "OK" },
    { role: "tool", tool_call_id: "missing", content: "orphan" },
  ]);
  await a.click(/^Messages/);
  const depth = (i) => Number(messageRow(i).dataset.depth);
  assert.deepEqual(
    Array.from({ length: 10 }, (_, i) => depth(i)),
    [0, 0, 1, 1, 2, 2, 1, 0, 1, 1],
  );
  assert.equal(messageRow(8).dataset.prompt, "8");
  assert.equal(messageRow(9).querySelectorAll("summary button").length, 0);
  assert.match(messageRow(4).querySelector("summary").textContent, /terminal\(pytest orbit.py\)/);
  const input = document.querySelector('[aria-label="Search messages"]');
  await a.settle(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(
      input,
      "unique-result",
    );
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  assert.equal(!!messageRow(3), false);
  await openMessage(a, 4);
  assert.match(messageRow(4).querySelector(".rdv-message-body").textContent, /pytest orbit.py/);
  assert.equal(messageRow(4).querySelectorAll("summary button").length, 0);
  assert.equal(input.value, "unique-result");
  assert.equal(!!messageRow(3), false);
  assert.equal(messageRow(4).open, true);
  await a.settle(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(input, "");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await openMessage(a, 3);
  const second = messageRow(3).querySelector('[data-call="1"]');
  assert.match(second.textContent, /pytest orbit.py/);
  assert.equal(messageRow(3).querySelectorAll(".rdv-call").length, 2);
  await a.settle(() => second.querySelectorAll("button")[1].click());
  assert.equal(a.copied.at(-1), "$.messages[3].tool_calls[1].arguments");
});

test("expanded results show the original long command; ambiguous IDs stay ungrouped", async (t) => {
  const command = "pytest " + "suite/".repeat(25) + "test_orbit.py";
  const run = { id: "a", function: { name: "terminal", arguments: JSON.stringify({ command }) } };
  const a = await withMessages(t, [
    message("Check"),
    { role: "assistant", tool_calls: [run] },
    { role: "tool", tool_call_id: "a", content: "done" },
    { role: "assistant", tool_calls: [run, run] },
    { role: "tool", tool_call_id: "a", content: "unknown" },
    message("Next"),
    { role: "tool", tool_call_id: "a", content: "unmatched" },
  ]);
  await a.click(/^Messages/);
  await openMessage(a, 2);
  assert.ok(messageRow(2).querySelector(".rdv-origin").textContent.includes(command));
  for (const i of [4, 6]) assert.equal(messageRow(i).dataset.depth, "1");
});

test("parallel results follow their own calls without renumbering or changing copied paths", async (t) => {
  const invoke = (...ids) => ({
    role: "assistant",
    tool_calls: ids.map((id) => ({
      id,
      function: { name: "lookup", arguments: JSON.stringify({ query: id }) },
    })),
  });
  const result = (id) => ({ role: "tool", tool_call_id: id, content: "found" });
  const a = await withMessages(t, [
    { role: "system", content: "policy" },
    message("Inspect"),
    invoke("a"),
    invoke("b"),
    invoke("c", "d"),
    result("d"),
    result("b"),
    result("a"),
    result("c"),
    result("missing"),
    message("Done"),
  ]);
  await a.click(/^Messages/);
  const order = () =>
    [...document.querySelectorAll(".rdv-message[data-index]")].map((el) => Number(el.dataset.index) + 1);
  assert.deepEqual(order(), [1, 2, 3, 8, 4, 7, 5, 9, 6, 10, 11]);
  for (const [i, label] of [
    [2, "tool call"],
    [4, "2 tool calls"],
    [7, "tool result"],
  ]) {
    const header = messageRow(i).querySelector("summary");
    assert.equal(header.querySelector(".rdv-role").textContent, label);
    assert.doesNotMatch(header.textContent, /assistant|1 tool call/);
    assert.equal(header.querySelectorAll("small").length, 1, "only the message number, no count badge");
  }
  assert.equal(messageRow(7).dataset.depth, "2");
  assert.equal(messageRow(7).querySelectorAll("summary button").length, 0);
  await openMessage(a, 7);
  await a.settle(() =>
    [...messageRow(7).querySelectorAll("button")].find((b) => b.textContent === "Copy JSONPath").click(),
  );
  assert.equal(a.copied.at(-1), "$.messages[7]");
  await a.click(/^Request order$/);
  assert.deepEqual(order(), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]);
  assert.equal(messageRow(7).dataset.depth, "1");
  assert.equal(messageRow(7).open, true);
  await a.click(/^Group results$/);
  assert.deepEqual(order(), [1, 2, 3, 8, 4, 7, 5, 9, 6, 10, 11]);
  const input = document.querySelector('[aria-label="Search messages"]');
  await a.settle(() => {
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set.call(input, "found");
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  assert.equal(messageRow(7).dataset.depth, "1");
  assert.deepEqual(order(), [8, 7, 9, 6, 10]);
  assert.equal(messageRow(6).dataset.depth, "1");
});

test("Instructions opens the first prompt section for a developer message at index 1", async (t) => {
  const instructions = {
    ...detail,
    messages: [message("Do work"), { role: "developer", content: "Follow policy." }],
    analysis: {
      composition: {
        total_characters: 14,
        parts: [{ key: "instructions", label: "Instructions", characters: 14, message_indices: [1] }],
      },
      prompt_sections: [
        { ...detail.analysis.prompt_sections[0], message_index: 1, content: "Follow policy." },
      ],
    },
  };
  const a = await mount(t, (url) => (url === "/dumps/" + meta.file ? instructions : undefined));
  await a.click(/^Instructions/);
  assert.equal(a.btn(/^Prompt map/).getAttribute("aria-pressed"), "true");
  assert.match(document.querySelector("details[open]")?.textContent || "", /Follow policy\./);
});

test("a running older gateway can still show developer prompt sections and reclassify history", async (t) => {
  const developer = {
    role: "developer",
    content: [{ type: "input_text", text: "Follow policy.\n## Skills\nUse tools." }],
  };
  const size = JSON.stringify(developer).length;
  const legacy = {
    ...detail,
    messages: [developer, message("Do work")],
    analysis: {
      prompt_sections: [],
      composition: {
        total_characters: size,
        estimated_tokens: Math.ceil(size / 4),
        parts: [
          { key: "history", label: "Conversation history", characters: size, message_indices: [0] },
          { key: "instructions", label: "Instructions / system", characters: 0, message_indices: [] },
        ],
      },
    },
  };
  const a = await mount(t, (url) => (url === "/dumps/" + meta.file ? legacy : undefined));
  assert.ok(a.btn(/^Prompt map 2$/));
  assert.match(a.btn(/^Instructions \/ system/).textContent, /100\.0%/);
  assert.match(a.btn(/^Conversation history/).textContent, /0\.0%/);
  await a.click(/^Skills/);
  assert.match(document.querySelector("details[open]").textContent, /Use tools\./);
  await a.click(/^Copy JSON$/);
  assert.equal(JSON.parse(a.copied.at(-1)).analysis.prompt_sections[1].content, "Use tools.");
  assert.equal(legacy.analysis.prompt_sections.length, 0);
});
