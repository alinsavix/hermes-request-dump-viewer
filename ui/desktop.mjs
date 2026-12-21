import * as React from "react";
import * as sdk from "@hermes/plugin-sdk";

const { createElement: h, useState, useRef, useMemo, useLayoutEffect } = React;
const { host, useValue, useQuery } = sdk;
const id = "request-dump-viewer";
const path = "/request-dumps";
const styles = `/* scoped styles */`;
const number = (n) => (Number.isFinite(n) ? n.toLocaleString() : "—");
const button = (label, onClick, props) => h("button", { type: "button", onClick, ...props }, label);
const div = (className, ...children) => h("div", { className }, ...children);
const note = (label) => h("small", null, label);
const err = (label) => h("div", { className: "rdv-error", role: "alert" }, label);
const rank = (items = []) =>
  items.map((item, index) => ({ ...item, index })).sort((a, b) => b.characters - a.characters);
const scopeKey = () =>
  JSON.stringify([
    host.state.connectionId?.get(),
    host.state.profile.get(),
    host.state.gateway.get(),
    sdk.gatewayActivationEpoch?.(),
  ]);

export default {
  id,
  name: "Request Dumps",
  defaultEnabled: false,
  register(ctx) {
    const Page = createPage(ctx);
    ctx.register({ id: "viewer", area: sdk.ROUTES_AREA, data: { path }, render: () => h(Page) });
    ctx.register({
      id: "nav",
      area: sdk.SIDEBAR_NAV_AREA,
      data: { path, label: "Request Dumps", codicon: "inspect" },
    });
    ctx.register({
      id: "open",
      area: sdk.PALETTE_AREA,
      data: {
        id: id + ".open",
        label: "Open Request Dumps",
        keywords: ["LLM", "requests", "capture", "tokens", "prompt", "diff"],
        run: () => host.navigate(path),
      },
    });
  },
};

function createPage(ctx) {
  /* shared renderers */
  async function copyText(value) {
    const ok = await ctx.os.writeClipboard(text(value));
    host.notify({ kind: ok ? "success" : "error", message: ok ? "Copied" : "Clipboard unavailable" });
  }

  // A new mount gets a fresh cache namespace. Never share dump data across
  // connections, even for identical filenames and agent names.
  const Scope = React.createContext(null);
  function useRead(url, select) {
    const scope = React.useContext(Scope);
    return useQuery({
      queryKey: [id, scope.key, scope.instance, url],
      enabled: !!url,
      select,
      retry: false,
      gcTime: 0,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      queryFn: async () => {
        if (!scope.current()) throw Error("Agent changed");
        const value = await ctx.rest(url, { timeoutMs: 60000 });
        if (!scope.current()) throw Error("Agent changed");
        return value;
      },
    });
  }
  function Page() {
    useValue(host.state.profile);
    useValue(host.state.gateway);
    useValue(host.state.connectionId || host.state.profile);
    const key = scopeKey();
    const scope = useMemo(
      () => ({
        key,
        instance: crypto.randomUUID(),
        active: true,
        current() {
          return this.active && key === scopeKey();
        },
      }),
      [key],
    );
    useLayoutEffect(() => {
      scope.active = true;
      return () => {
        scope.active = false;
      };
    }, [scope]);
    return h(Scope.Provider, { value: scope, key }, h(Viewer));
  }

  // Desktop hot-reloads independently of the gateway. Older backends put
  // developer instructions in history. Work only from the redacted detail,
  // and leave modern responses and React Query's original cache untouched.
  function withDeveloperPrompts(detail) {
    const { analysis, messages } = detail;
    const composition = analysis?.composition;
    const history = composition?.parts?.find((part) => part.key === "history");
    const indices = history?.message_indices?.filter((i) => messages[i]?.role === "developer");
    if (!indices?.length || !composition.parts.some((part) => part.key === "instructions"))
      return detail;
    const sections = [...(analysis.prompt_sections || [])];
    const length = (str) => Array.from(str).length;
    let moved = 0;
    for (const index of indices) {
      const message = messages[index];
      moved += length(JSON.stringify(message));
      const blocks = Array.isArray(message.content) ? message.content : [message.content];
      const content = blocks
        .map((b) =>
          typeof b === "string" ? b : ["text", "input_text"].includes(b?.type) ? b.text : null,
        )
        .filter((b) => typeof b === "string")
        .join("\n");
      let title = "Core instructions",
        lines = [];
      function flush() {
        const content = lines.join("\n").trim();
        lines = [];
        if (!content) return;
        const characters = length(content);
        sections.push({
          id: `developer-${index}-${sections.length}`,
          title,
          category: "Developer instructions",
          content,
          characters,
          estimated_tokens: Math.ceil(characters / 4),
          message_index: index,
        });
      }
      for (const line of content.split(/\r?\n/)) {
        const heading =
          line.match(/^#{1,6}\s+(.+?)\s*$/) ||
          line.match(
            /^(MEMORY \(your personal notes\)|USER PROFILE \(who the user is\)|Current Session Context)(?:\s+\[[^\]]+\])?\s*$/i,
          );
        if (heading) {
          flush();
          title = heading[1].trim();
        } else lines.push(line);
      }
      flush();
    }
    // Redaction may have changed the original character count. Preserve
    // the server's total and never transfer more than the history contains.
    moved =
      indices.length === history.message_indices.length
        ? history.characters
        : Math.min(moved, history.characters);
    const parts = composition.parts.map((part) => {
      const add = part.key === "instructions";
      if (!add && part !== history) return part;
      const characters = part.characters + (add ? moved : -moved);
      const message_indices = add
        ? [...part.message_indices, ...indices].sort((a, b) => a - b)
        : part.message_indices.filter((i) => messages[i]?.role !== "developer");
      return { ...part, characters, estimated_tokens: Math.ceil(characters / 4), message_indices };
    });
    sections.sort((a, b) => a.message_index - b.message_index);
    return {
      ...detail,
      analysis: { ...analysis, composition: { ...composition, parts }, prompt_sections: sections },
    };
  }

  function Overview({ detail, tools, go }) {
    const a = detail.analysis || {},
      c = a.composition || {};
    const parts = rank(c.parts),
      sections = rank(a.prompt_sections);
    const unmatched = (a.tool_interactions || []).filter((x) => x.status !== "matched");
    const orphan = a.orphan_tool_results || [];
    const pct = (part) => (c.total_characters ? (part.characters * 100) / c.total_characters : 0);
    const destinations = { instructions: "Prompt map", tools: "Schemas", options: "Details" };
    const top = (label, items, tab) =>
      h(
        "section",
        null,
        h("h3", null, label),
        !items.length && note("None in this request"),
        items
          .slice(0, 5)
          .map((item) =>
            button(
              [
                h("span", { key: "label", className: "clip" }, item.title),
                h("small", { key: "tokens" }, "≈" + number(item.estimated_tokens) + " tok"),
              ],
              () => go(tab, item.index),
              { key: item.index, className: "rank", title: item.title },
            ),
          ),
      );
    return div(
      "overview",
      div(
        "metrics",
        ...[
          ["Estimated tokens", c.estimated_tokens],
          ["Characters", c.total_characters],
          ["Messages", detail.messages.length],
          ["Tool calls", a.tool_interactions?.length],
        ].map(([label, n]) => div("metric", note(label), h("strong", null, number(n)))),
      ),
      detail.error &&
        button("Request error · View details", () => go("Details"), { className: "warning" }),
      unmatched.length > 0 &&
        button(
          `${unmatched.length} tool calls without exactly one result`,
          () => go("Messages", unmatched[0].call_message_index),
          { className: "warning" },
        ),
      orphan.length > 0 &&
        button(
          `${orphan.length} orphaned tool result${orphan.length === 1 ? "" : "s"}`,
          () => go("Messages", orphan[0].message_index),
          { className: "warning" },
        ),
      h(
        "section",
        null,
        h("h3", null, "Request composition"),
        div(
          "bar",
          ...parts.map((part) =>
            h("i", { className: part.key, title: part.label, style: { width: pct(part) + "%" } }),
          ),
        ),
        div("part legend", note("Source"), note("Share"), note("Characters"), note("Est. tokens")),
        parts.map((part) =>
          button(
            [
              h("span", { key: 0 }, h("i", { className: part.key }), part.label),
              h("span", { key: 1 }, pct(part).toFixed(1) + "%"),
              h("span", { key: 2 }, number(part.characters)),
              h("strong", { key: 3 }, number(part.estimated_tokens)),
            ],
            () => {
              const target =
                part.key === "instructions"
                  ? a.prompt_sections?.findIndex((s) => part.message_indices?.includes(s.message_index))
                  : part.message_indices?.[0];
              go(destinations[part.key] || "Messages", target);
            },
            {
              key: part.key,
              className: "part",
              title: part.message_indices?.length
                ? "Messages: " + part.message_indices.map((i) => i + 1).join(", ")
                : part.label,
            },
          ),
        ),
        note(c.estimation || "Token counts are estimates."),
      ),
      div(
        "rankings",
        top("Largest prompt sections", sections, "Prompt map"),
        top("Largest schemas", tools, "Schemas"),
      ),
    );
  }

  function Entries({ items, schemas }) {
    return div(
      "entries",
      !items.length && note("None in this request"),
      ...items.map((item) => {
        const value = schemas ? item.tool.function || item.tool : item.content;
        const jsonPath = schemas
          ? `$.tools[${item.index}]` + (item.tool.function ? ".function" : "")
          : `$.analysis.prompt_sections[${item.index}]`;
        return h(
          "details",
          { key: item.index, "data-index": item.index },
          h(
            "summary",
            null,
            h("strong", null, item.title),
            h(
              "span",
              { className: "clip" },
              schemas
                ? text(value.description)
                : `${item.category || "Prompt"} · msg #${item.message_index + 1}`,
            ),
            note(`${number(item.characters)} chars · ≈${number(item.estimated_tokens)} tok`),
          ),
          div(
            "rdv-item-actions",
            button(schemas ? "Copy schema" : "Copy section", () => copyText(value)),
            button("Copy JSONPath", () => copyText(jsonPath)),
          ),
          h(Content, { value }),
        );
      }),
    );
  }

  function operation(call) {
    const fn = call?.function || call;
    if (fn?.name !== "terminal" && fn?.name !== "execute_code") return toolHeader(call);
    const args = parsed(fn.arguments);
    const target = fn.name === "terminal" ? args?.command : args?.code?.split?.("\n")[0];
    return target ? `${fn.name}(${toolArgumentPreview(target)})` : fn.name;
  }

  function previewFor(m, calls, result) {
    if (m.role === "tool") {
      const name = m._tool_call ? operation(m._tool_call) : text(m.name);
      const status = toolResultSummary(m);
      const duration = result?.duration_seconds != null && formatDuration(result.duration_seconds);
      return (
        [name, status, duration && !status.includes(duration) && duration].filter(Boolean).join(" · ") ||
        messageSummary(m, calls)
      );
    }
    const plain = Array.isArray(m.content)
      ? m.content
          .map((block) => block?.text)
          .filter(Boolean)
          .join(" ")
      : "";
    const preview = plain ? messageSummary({ ...m, content: plain }, calls) : messageSummary(m, calls);
    if (!calls.length) return preview;
    const hasText = Array.isArray(m.content) ? m.content.length : text(m.content).trim();
    return [hasText && preview, calls.map(operation).join(", ")].filter(Boolean).join(" · ");
  }

  function callArguments(call, path) {
    const nested = call?.function;
    const fromFunction =
      nested?.arguments != null ||
      (!Object.hasOwn(call ?? {}, "arguments") && Object.hasOwn(nested ?? {}, "arguments"));
    const source = fromFunction ? nested : call;
    if (!Object.hasOwn(source ?? {}, "arguments")) return null;
    return {
      value: source.arguments,
      path: path + (fromFunction ? ".function.arguments" : ".arguments"),
    };
  }

  function CallOrigin({ origin }) {
    const fn = origin.call.function ?? origin.call;
    const args = parsed(callArguments(origin.call, "")?.value);
    // Keep short previews in the timeline, but don't clip long commands or
    // drop secondary arguments when inspecting a result.
    const value =
      fn.name === "terminal" && typeof args?.command === "string" && Object.keys(args).length === 1
        ? args.command
        : text(args);
    return div(
      "rdv-origin",
      h("strong", null, `Call #${origin.index + 1}`),
      h("code", null, `${text(fn.name) || "tool"}(${value})`),
    );
  }

  function ArgumentActions({ args }) {
    return (
      args &&
      h(
        React.Fragment,
        null,
        button("Copy arguments", () => copyText(args.value)),
        button("Copy argument path", () => copyText(args.path), { title: args.path }),
      )
    );
  }

  // Index before filtering: row numbers and JSONPaths always refer to the
  // request, never to positions in a search result or a collapsed turn.
  function threadedMessages(raw) {
    let prompt;
    const calls = new Map();
    return collapseReasoningFollowups(raw).map(({ message, index }) => {
      if (message.role === "user") {
        prompt = index + 1;
        calls.clear();
      }
      const depth = prompt && !["user", "system", "developer"].includes(message.role) ? 1 : 0;
      const resultId = message.tool_call_id ?? message._tool_call?.id ?? message._tool_call?.call_id;
      const origin = message.role === "tool" && resultId != null ? calls.get(String(resultId)) : null;
      if (Array.isArray(message.tool_calls)) {
        message.tool_calls.forEach((call, position) => {
          const id = call?.id ?? call?.call_id;
          if (id == null || id === "") return;
          const key = String(id);
          // Do not group a result under an ambiguous call ID.
          calls.set(key, calls.has(key) ? null : { index, position, call });
        });
      }
      return {
        message,
        index,
        origin,
        prompt: depth ? prompt : undefined,
        depth,
      };
    });
  }

  // Keep the source indices intact. Each parent sorts before its results;
  // for batches, use call position, then arrival order within each call.
  function byCall(a, b) {
    return (
      (a.origin?.index ?? a.index) - (b.origin?.index ?? b.index) ||
      (a.origin?.position ?? -1) - (b.origin?.position ?? -1) ||
      a.index - b.index
    );
  }

  function Message({ entry, nested }) {
    const { message: m, index, origin, prompt, depth } = entry;
    const calls = Array.isArray(m.tool_calls) ? m.tool_calls : [];
    const [open, setOpen] = useState(false);
    const result = m.role === "tool" && parsed(m.content);
    const display = origin
      ? { ...m, _tool_call: origin.call, name: origin.call.function?.name ?? origin.call.name ?? m.name }
      : m;
    const preview = previewFor(display, calls, result);
    const encrypted = m.role === "reasoning" && m.content?.encrypted_content;
    const path = `$.messages[${index}]`;
    const argsFor = (j) => callArguments(calls[j], `${path}.tool_calls[${j}]`);
    return h(
      "details",
      {
        className: m.context_compressed ? "rdv-message compressed" : "rdv-message",
        "data-depth": nested ? depth + 1 : depth,
        "data-prompt": prompt,
        "data-index": index,
        "data-speaker": calls.length ? "call" : text(m.role),
        onToggle: (e) => setOpen(e.currentTarget.open),
      },
      h(
        "summary",
        null,
        h("small", { title: prompt ? `In reply to prompt #${prompt}` : undefined }, "#" + (index + 1)),
        h(
          "span",
          { className: "rdv-role" },
          calls.length > 0
            ? calls.length === 1
              ? "tool call"
              : `${calls.length} tool calls`
            : m.role === "tool"
              ? "tool result"
              : text(m.role) || "unknown",
        ),
        m.status && note(text(m.status)),
        m.phase && note(text(m.phase)),
        m._responses_kind === "instructions" && note("Responses instructions"),
        m._request_field === "system" && note("Top-level system"),
        m.context_compressed && h("small", { className: "rdv-compressed" }, "Context compressed"),

        h("span", { className: "rdv-message-preview", title: preview }, preview),
        m.persisted_at != null && note(whenUnixSeconds(m.persisted_at)),
      ),
      open &&
        div(
          "rdv-message-body",
          div(
            "rdv-item-actions",
            button("Copy message", () => copyText(m)),
            button("Copy JSONPath", () => copyText(path), { title: path }),
            calls.length === 1 && h(ArgumentActions, { args: argsFor(0) }),
          ),
          origin && h(CallOrigin, { origin }),
          encrypted
            ? div(
                "opaque",
                note("Opaque provider payload"),
                m.content.summary && h(Content, { value: m.content.summary }),
              )
            : (!calls.length || (Array.isArray(m.content) ? m.content.length : !!m.content)) &&
                h(Content, { value: m.content }),
          ...calls.map((call, j) => {
            const args = argsFor(j);
            return h(
              "section",
              { key: j, className: "rdv-call", "data-call": j },
              calls.length > 1 &&
                div(
                  "rdv-item-actions",
                  h(
                    "strong",
                    null,
                    `${j + 1}. ${text(call?.function?.name ?? call?.name) || "Tool call"}`,
                  ),
                  h(ArgumentActions, { args }),
                ),
              args ? h(DataTree, { value: parsed(args.value) }) : note("No arguments supplied"),
            );
          }),
          m.tool_call_id != null && note("Call ID: " + text(m.tool_call_id)),
        ),
    );
  }

  function Messages({ messages, sessionId }) {
    const [search, setSearch] = useState("");
    const [role, setRole] = useState("");
    const [grouped, setGrouped] = useState(true);
    function changeOrder(value) {
      cursor.current = -1;
      setGrouped(value);
    }
    const cursor = useRef(-1),
      rows = useRef();
    const outcome = useRead(sessionId && `/sessions/${encodeURIComponent(sessionId)}/outcome`);
    const needle = search.trim().toLowerCase();
    const filtered = useMemo(
      () =>
        messages.filter(({ message: m }) => {
          if (
            role === "conversation" &&
            !(m.role === "user" || (m.role === "assistant" && !m.tool_calls?.length))
          )
            return false;
          if (role === "tools" && !(m.role === "tool" || m.tool_calls?.length)) return false;
          return !needle || text(m).toLowerCase().includes(needle);
        }),
      [messages, needle, role],
    );
    const visible = useMemo(
      () => (grouped ? [...filtered].sort(byCall) : filtered),
      [filtered, grouped],
    );
    const visibleIds = new Set(visible.map((entry) => entry.index));
    const showOutcome =
      role !== "tools" &&
      outcome.data?.found &&
      (!needle || text(outcome.data.content).toLowerCase().includes(needle));
    function jump(e) {
      if (e.key !== "Enter") return;
      e.preventDefault();
      const all = rows.current.querySelectorAll(".rdv-message");
      if (!all.length) return;
      const last = cursor.current < 0 && e.shiftKey ? 0 : cursor.current;
      cursor.current = (last + all.length + (e.shiftKey ? -1 : 1)) % all.length;
      const node = all[cursor.current];
      node.open = true;
      node.scrollIntoView({ block: "center" });
    }
    return div(
      "messages",
      div(
        "filters",
        h("input", {
          type: "search",
          placeholder: "Search messages · Enter / Shift+Enter",
          value: search,
          "aria-label": "Search messages",
          onKeyDown: jump,
          onChange: (e) => {
            setSearch(e.target.value);
            cursor.current = -1;
          },
        }),
        h(
          "select",
          {
            "aria-label": "Show messages",
            value: role,
            onChange: (e) => {
              setRole(e.target.value);
              cursor.current = -1;
            },
          },
          h("option", { value: "" }, "All roles"),
          h("option", { value: "conversation" }, "Conversation"),
          h("option", { value: "tools" }, "Tools"),
        ),
        h(
          "div",
          { className: "rdv-order", role: "group", "aria-label": "Message order" },
          button("Group results", () => changeOrder(true), {
            "aria-pressed": grouped,
            title: "Show each result below its tool call",
          }),
          button("Request order", () => changeOrder(false), {
            "aria-pressed": !grouped,
            title: "Keep messages in the original provider request order",
          }),
        ),
        note(`${filtered.length + Number(!!showOutcome)} shown`),
      ),
      h(
        "div",
        { ref: rows },
        visible.map((entry) =>
          h(Message, {
            key: entry.index,
            entry,
            nested: grouped && entry.origin && visibleIds.has(entry.origin.index),
          }),
        ),
        showOutcome && h(OutcomeMessage, { value: outcome.data }),
        !filtered.length && !showOutcome && note("No matching messages."),
        outcome.isError && err("Could not load the stored session outcome."),
      ),
    );
  }

  function Changes({ file, select, expansion }) {
    const diff = useRead(`/dumps/${encodeURIComponent(file)}/diff`);
    return h(
      DiffExpansion.Provider,
      { value: expansion },
      h(Diff, {
        value: diff.data,
        error: diff.error,
        loading: diff.isPending,
        onRetry: () => diff.refetch(),
        onSelect: select,
      }),
    );
  }
  function Inspector({ detail, tab, setTab, select }) {
    const [target, setTarget] = useState(null),
      scroll = useRef();
    const [expansion, setExpansion] = useState(null);
    const messages = useMemo(() => threadedMessages(detail.messages), [detail]);
    const tools = useMemo(
      () =>
        rank(
          detail.tools.map((tool) => {
            const characters = estimatedSchemaCharacters(tool);
            return {
              tool,
              characters,
              estimated_tokens: Math.ceil(characters / 4),
              title: text((tool.function || tool).name) || "Unnamed tool",
            };
          }),
        ),
      [detail],
    );
    const go = (name, index) => {
      setTab(name);
      setTarget(index);
      setExpansion(null);
    };
    function expand(open) {
      if (tab === "Diff") return setExpansion({ open });
      scroll.current.querySelectorAll("details").forEach((el) => {
        el.open = open;
      });
    }
    useLayoutEffect(() => {
      scroll.current.scrollTop = 0;
      if (!Number.isInteger(target)) return;
      const row = scroll.current.querySelector(`[data-index="${target}"]`);
      if (row) {
        row.open = true;
        row.scrollIntoView({ block: "nearest" });
      }
    }, [tab, target]);
    const sections = detail.analysis?.prompt_sections || [];
    const counts = { Messages: messages.length, "Prompt map": sections.length, Schemas: tools.length };
    const { meta } = detail;
    return h(
      "main",
      null,
      div(
        "tabs",
        ...["Overview", "Messages", "Prompt map", "Schemas", "Diff", "Details"].map((name) =>
          button(name + (counts[name] != null ? ` ${counts[name]}` : ""), () => go(name), {
            "aria-pressed": tab === name,
          }),
        ),
      ),
      tab !== "Overview" &&
        div(
          "actions",
          button("Expand all", () => expand(true)),
          button("Collapse all", () => expand(false)),
        ),
      h(
        "div",
        { ref: scroll, className: "rdv-scroll" },
        h(
          RenderBoundary,
          { scope: tab, resetKey: detail, key: tab },
          tab === "Overview"
            ? h(Overview, { detail, tools, go })
            : tab === "Prompt map"
              ? h(Entries, { items: sections.map((s, index) => ({ ...s, index })) })
              : tab === "Schemas"
                ? h(Entries, { items: tools, schemas: true })
                : tab === "Messages"
                  ? h(Messages, { messages, sessionId: meta.session_id })
                  : tab === "Diff"
                    ? h(Changes, { file: meta.file, select, expansion })
                    : h(DataTree, {
                        value: {
                          meta,
                          request: detail.request,
                          response: detail.response,
                          error: detail.error,
                        },
                      }),
        ),
      ),
    );
  }

  function Timeline({ items, selected, select }) {
    const index = items.findIndex((item) => item.file === selected);
    const current = items[index],
      strip = useRef();
    const max = items.reduce((n, item) => Math.max(n, item.estimated_tokens || 0), 1);
    useLayoutEffect(() => {
      strip.current
        ?.querySelector('[aria-current="true"]')
        ?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }, [index]);
    if (!current) return null;
    const delta = (n) => (n > 0 ? "+" : "");
    return div(
      "timeline",
      div(
        "line",
        button("‹", () => select(items[index - 1].file), {
          "aria-label": "Previous request",
          disabled: index === 0,
        }),
        h("strong", null, `Request ${index + 1} of ${items.length}`),
        button("›", () => select(items[index + 1].file), {
          "aria-label": "Next request",
          disabled: index === items.length - 1,
        }),
        current.token_delta != null &&
          note(`${delta(current.token_delta)}${number(current.token_delta)} est. tokens`),
        current.size_delta != null &&
          note(
            `${delta(current.size_delta)}${current.size_delta < 0 ? "−" : ""}${bytes(Math.abs(current.size_delta))}`,
          ),
        current.context_compressed && h("b", { className: "warning" }, "Context compressed"),
      ),
      h(
        "div",
        { className: "strip", ref: strip, "aria-label": "Estimated tokens per request" },
        items.map((item, i) =>
          button(
            [
              h("i", {
                key: "bar",
                style: { height: Math.max(2, (22 * (item.estimated_tokens || 0)) / max) + "px" },
              }),
              String(i + 1),
            ],
            () => select(item.file),
            {
              key: item.file,
              "aria-current": i === index ? "true" : undefined,
              className: item.context_compressed ? "compressed" : "",
              "aria-label": `View request ${i + 1}`,
              title: `#${i + 1} · ${when(item.timestamp)} · ${text(item.model)} · ≈${number(item.estimated_tokens)} tokens · ${bytes(item.size)}${item.context_compressed ? " · Context compressed" : ""}`,
            },
          ),
        ),
      ),
    );
  }

  function Confirm({ action, cancel, accept, count, file }) {
    const ref = useRef();
    useLayoutEffect(() => {
      const node = ref.current;
      node.showModal?.();
      return () => node.close?.();
    }, []);
    const [title, warning, verb] = {
      start: [
        "Capture provider requests?",
        "The gateway will save subsequent requests to disk, including private prompts and tool data. Capture is process-wide and may include other profiles. Stop it when finished. This switch requests capture; it cannot verify the gateway state.",
        "Start capture",
      ],
      delete: [
        "Delete all request dumps?",
        `Permanently remove every request_dump_*.json in this agent’s sessions directory, including files outside the filter and new arrivals. Last count: ${count}. This cannot be undone.`,
        "Delete permanently",
      ],
      raw: [
        "Export the unredacted request?",
        `${file} may include credentials, cookies, tokens, private prompts and tool arguments. Choose a trusted folder.`,
        "Save unredacted JSON",
      ],
    }[action];
    return h(
      "dialog",
      { role: "alertdialog", ref, "aria-label": title, onCancel: cancel },
      h("h3", null, title),
      h("p", null, warning),
      div(
        "actions",
        button("Cancel", cancel, { autoFocus: true }),
        button(verb, accept, { className: "warning" }),
      ),
    );
  }

  function Controls({ detail, list, onDelete, toggle, expanded }) {
    const scope = React.useContext(Scope),
      client = sdk.useQueryClient();
    const capture = useRead("/capture");
    const [confirm, setConfirm] = useState(null),
      [busy, setBusy] = useState(false),
      [error, setError] = useState("");
    const count = list.data?.dump_count || 0,
      file = detail?.meta.file;
    const enabled = capture.data?.enabled;
    const valid =
      !capture.isError &&
      typeof enabled === "boolean" &&
      !["invalid", "unavailable"].includes(capture.data?.source);
    const refresh = () => client.invalidateQueries({ queryKey: [id, scope.key, scope.instance] });
    async function perform(action) {
      setConfirm(null);
      if (busy || !scope.current()) return;
      setBusy(true);
      setError("");
      try {
        if (action === "refresh") await refresh();
        else if (action === "start" || action === "stop") {
          const enabled = action === "start";
          try {
            await ctx.rest("/capture", { method: "PUT", body: { enabled } });
          } catch {
            // The write may have succeeded even if its response was lost. Verify below.
          }
          if (!scope.current()) return;
          const result = await capture.refetch();
          if (result.isError || result.data?.enabled !== enabled)
            throw Error("Capture setting could not be verified. Refresh to check.");
        } else if (action === "delete") {
          const result = await ctx.rest("/dumps", { method: "DELETE", timeoutMs: 60000 });
          if (!scope.current()) return;
          onDelete();
          await refresh();
          if (result.failed)
            throw Error(`Deleted ${result.deleted}; ${result.failed} files could not be deleted.`);
        } else {
          const picked = await ctx.files.requestFolder();
          if (!picked.ok) throw Error(picked.error || "Could not choose a folder.");
          if (!picked.folder || !scope.current()) return;
          const raw = action === "raw";
          const data = raw
            ? await ctx.rest(`/dumps/${encodeURIComponent(file)}/raw`, { timeoutMs: 60000 })
            : detail;
          if (!scope.current()) return;
          const name = raw ? file : file.replace(/\.json$/, "-redacted.json");
          const saved = await ctx.files.writeText(
            picked.folder.id,
            name,
            JSON.stringify(data, null, 2) + "\n",
            { exclusive: true },
          );
          if (!saved.ok)
            throw Error(saved.error || "File was not saved. Choose a folder without an existing copy.");
          if (scope.current()) host.notify({ kind: "success", message: `Saved ${name}` });
        }
      } catch (e) {
        if (scope.current()) setError(e.message || "Operation failed. Refresh and try again.");
      } finally {
        setBusy(false);
      }
    }
    return h(
      React.Fragment,
      null,
      div(
        "toolbar",
        !!list.data?.items.length && button("Sessions", toggle, { "aria-expanded": expanded }),
        h("strong", null, "Request Dumps"),
        list.data &&
          note(
            `${list.data.items.length} session${list.data.items.length === 1 ? "" : "s"} · ${count} request${count === 1 ? "" : "s"}`,
          ),
        div("spacer"),
        button(
          "Capture: " + (!valid ? "unknown" : enabled ? "on" : "off"),
          () => (enabled ? perform("stop") : setConfirm("start")),
          {
            className: enabled ? "warning" : "",
            title: "Requested preflight capture setting, not a gateway acknowledgement",
            disabled: busy || !valid,
          },
        ),
        button(busy ? "Working…" : "Refresh", () => perform("refresh"), { disabled: busy }),
        button("Delete all dumps", () => setConfirm("delete"), {
          className: "delete",
          disabled: busy || !count || list.isError,
        }),
      ),
      !valid && !capture.isPending && err("Capture status unavailable. Refresh to retry."),
      enabled &&
        div(
          "warning",
          "Capture requested · May include other profiles on this gateway. Turn off when finished.",
        ),
      error && err(error),
      detail &&
        div(
          "heading",
          h("strong", null, text(detail.meta.model) || "Unknown model"),
          note(when(detail.meta.timestamp || detail.meta.modified)),
          note(bytes(detail.meta.size)),
          button(file, () => copyText(file), {
            className: "clip filename",
            title: "Copy request dump filename",
          }),
          button("Copy JSON", () => copyText(detail), { title: "Copy redacted JSON" }),
          button("Export redacted", () => perform("redacted"), { disabled: busy }),
          button("Export raw…", () => setConfirm("raw"), {
            disabled: busy,
            title: "Sensitive: unredacted JSON",
          }),
        ),
      confirm &&
        h(Confirm, {
          action: confirm,
          count,
          file,
          cancel: () => setConfirm(null),
          accept: () => perform(confirm),
        }),
    );
  }

  function Sessions({ items, session, choose }) {
    const [filter, setFilter] = useState("");
    const needle = filter.toLowerCase().trim();
    const visible = items.filter(
      (item) =>
        !needle ||
        [item.preview, item.model, item.file, item.session_id, item.reason, item.tool_names]
          .join(" ")
          .toLowerCase()
          .includes(needle),
    );
    return h(
      "aside",
      null,
      h("input", {
        type: "search",
        "aria-label": "Filter sessions",
        placeholder: "Filter sessions or tools…",
        value: filter,
        onChange: (e) => setFilter(e.target.value),
      }),
      div(
        "sessions",
        !visible.length && note("No matching sessions."),
        ...visible.map((item) =>
          button(
            [
              h("strong", { key: 0, className: "clip" }, text(item.model) || "Unknown model"),
              h("small", { key: 1 }, bytes(item.size)),
              h("span", { key: 2 }, text(item.preview || item.reason || item.file)),
              h("small", { key: 3 }, when(item.timestamp || item.modified)),
              h(
                "small",
                { key: 4 },
                `${item.message_count ?? "—"} messages · ${item.request_count || 1} request${item.request_count > 1 ? "s" : ""}`,
              ),
              item.parse_error && h("small", { key: 5, className: "warning" }, item.parse_error),
            ],
            () => choose(item),
            {
              key: item.file,
              "aria-current": session === item ? "true" : undefined,
              title: item.session_id || item.file,
            },
          ),
        ),
      ),
    );
  }

  function Viewer() {
    const [selection, setSelection] = useState({});
    const [tab, setTab] = useState("Overview");
    const [narrow, setNarrow] = useState(false),
      [show, setShow] = useState(null);
    const root = useRef();
    useLayoutEffect(() => {
      if (typeof ResizeObserver === "undefined") return;
      const observer = new ResizeObserver(([entry]) => setNarrow(entry.contentRect.width < 790));
      observer.observe(root.current);
      return () => observer.disconnect();
    }, []);
    const expanded = show ?? !narrow;
    const list = useRead("/dumps");
    const items = list.data?.items || [];
    const session =
      items.find((i) =>
        selection.sessionId ? i.session_id === selection.sessionId : i.file === selection.file,
      ) || items[0];
    const file =
      session?.session_id && session.session_id === selection.sessionId ? selection.file : session?.file;
    const select = (file) => setSelection({ file, sessionId: session.session_id });
    const detail = useRead(file && "/dumps/" + encodeURIComponent(file), withDeveloperPrompts);
    const timeline = useRead(
      session?.session_id && `/sessions/${encodeURIComponent(session.session_id)}/timeline`,
    );
    function choose(item) {
      setSelection({ file: item.file, sessionId: item.session_id });
      if (narrow) setShow(false);
    }
    return h(
      "div",
      { className: "rdv-desktop", ref: root },
      h("style", null, styles),
      h(Controls, {
        detail: detail.data,
        list,
        onDelete: () => setSelection({}),
        toggle: () => setShow(!expanded),
        expanded,
      }),
      list.isError &&
        err(
          "Could not refresh the request-dump-viewer backend. Check that the plugin is enabled for this agent, then Refresh.",
        ),
      list.isPending
        ? div("empty", "Loading sessions…")
        : !items.length
          ? !list.isError &&
            div(
              "empty",
              h("strong", null, "No request dumps yet"),
              note("Turn on capture, send a message, then Refresh. Stop capture when you’re done."),
            )
          : div(
              "workspace",
              expanded && h(Sessions, { items, session, choose }),
              (!narrow || !expanded) &&
                div(
                  "right",
                  timeline.isError && err("Timeline unavailable. Refresh to retry."),
                  timeline.data && h(Timeline, { items: timeline.data.items, selected: file, select }),
                  detail.isError &&
                    err(
                      "Could not load request. " +
                        (detail.data ? "Showing the last loaded detail. " : "") +
                        (detail.error.message || "Refresh to retry."),
                    ),
                  detail.isPending && div("empty", "Loading request…"),
                  detail.data && h(Inspector, { detail: detail.data, key: file, tab, setTab, select }),
                ),
            ),
    );
  }
  return Page;
}
