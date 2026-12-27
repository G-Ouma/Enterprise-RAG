const $ = (selector, root = document) => root.querySelector(selector);

// Text always goes in as text, never as HTML, because file names and answers come from other people's documents.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name in node && typeof value !== "string") node[name] = value;
    else node.setAttribute(name === "className" ? "class" : name, value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

let noticeTimer;
function notify(message) {
  const notice = $("#notice");
  notice.textContent = message;
  notice.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => (notice.hidden = true), 8000);
}

// Runs a form or button action once at a time and shows what went wrong.
function action(run) {
  return async (event) => {
    event.preventDefault();
    const target = event.currentTarget;
    const button = event.submitter ?? (target instanceof HTMLButtonElement ? target : $("button", target));
    if (button.disabled) return;
    button.disabled = true;
    try {
      await run(target);
    } catch (error) {
      notify(error.message);
    } finally {
      button.disabled = false;
    }
  };
}

// --- Talking to the API ---

// Kept for this tab only, and gone when it closes.
const session = {
  get: () => JSON.parse(sessionStorage.getItem("session") ?? "null"),
  set: ({ access_token, refresh_token }) => sessionStorage.setItem("session", JSON.stringify({ access_token, refresh_token })),
  clear: () => sessionStorage.removeItem("session"),
};

async function send(path, { method = "GET", body } = {}) {
  const isForm = body instanceof FormData;
  const headers = { Authorization: `Bearer ${session.get()?.access_token ?? ""}` };
  if (body && !isForm) headers["Content-Type"] = "application/json";
  try {
    return await fetch(`/v1/${path}`, { method, headers, body: isForm ? body : body && JSON.stringify(body) });
  } catch {
    throw new Error("Couldn't reach the server. Check your connection and try again.");
  }
}

// A refresh token works once, and using it twice ends the session, so requests that need a new one share it.
let renewing = null;
function renew() {
  renewing ??= (async () => {
    const response = await send("auth/refresh", { method: "POST", body: { refresh_token: session.get().refresh_token } });
    if (response.ok) session.set(await response.json());
    else if (response.status === 401) session.clear();
    return response.ok;
  })().finally(() => (renewing = null));
  return renewing;
}

async function request(path, options) {
  const wasSignedIn = Boolean(session.get());
  let response = await send(path, options);
  if (response.status === 401 && wasSignedIn && session.get() && await renew()) response = await send(path, options);
  if (response.ok) return response;
  if (wasSignedIn && !session.get()) showWelcome();
  const { error } = await response.json().catch(() => ({}));
  throw new Error(error?.message ?? "The server didn't give a usable reply. Try again in a minute.");
}

async function api(path, options) {
  const response = await request(path, options);
  return response.status === 204 ? null : response.json();
}

async function* streamed(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let waiting = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    waiting += value;
    const events = waiting.split("\n\n");
    waiting = events.pop();
    for (const event of events) {
      const [name, data] = event.split("\n");
      yield [name.slice("event: ".length), JSON.parse(data.slice("data: ".length))];
    }
  }
}

// --- Signing in ---

function showWelcome(isNew = false) {
  clearTimeout(refresh);
  talk.replaceChildren(); // the next person to sign in may be someone else
  $("#app").hidden = true;
  const field = (label, name, type, more) => el("label", {}, label, el("input", { name, type, required: true, ...more }));
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      session.set(await api(isNew ? "auth/register" : "auth/login", { method: "POST", body: Object.fromEntries(new FormData(form)) }));
      start();
    }),
  },
  el("div", {}, el("h1", {}, isNew ? "Create an organisation" : "Sign in"),
    el("p", { className: "quiet" }, "Ask questions about your organisation's documents, and see where each answer comes from.")),
  isNew && field("Organisation name", "organisation_name", "text", { maxLength: 100, autocomplete: "organization" }),
  field("Email", "email", "email", { autocomplete: "username" }),
  field(isNew ? "Password (at least 10 characters)" : "Password", "password", "password",
    isNew ? { minLength: 10, autocomplete: "new-password" } : { autocomplete: "current-password" }),
  el("button", { className: "main" }, isNew ? "Create" : "Sign in"),
  el("button", { type: "button", className: "plain", onclick: () => showWelcome(!isNew) },
    isNew ? "I already have an account" : "Create an organisation instead")));
  $("#welcome").hidden = false;
}

// --- Ask ---

const talk = el("div", { className: "talk" }); // kept while you visit the Documents page

function askPage(page) {
  const question = el("textarea", {
    required: true, maxLength: 2000, "aria-label": "Your question", placeholder: "Ask about your documents",
    onkeydown: (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        event.target.form.requestSubmit();
      }
    },
  });
  const form = el("form", {
    className: "ask",
    onsubmit: action(async () => {
      const asked = question.value.trim();
      if (!asked) return;
      const answer = el("div", { className: "answer", role: "status" }, el("span", { className: "quiet" }, "Reading your documents…"));
      const article = el("article", {}, el("p", { className: "asked" }, asked), answer);
      talk.append(article);
      article.scrollIntoView({ block: "center" });
      question.value = "";
      try {
        await ask(asked, answer, article);
      } catch (error) {
        article.remove();
        if (!question.value) question.value = asked;
        throw error;
      }
      question.focus();
    }),
  }, question, el("button", { className: "main" }, "Ask"));
  page.replaceChildren(
    el("div", {}, el("h1", {}, "What do you need to know?"),
      el("p", { className: "quiet" }, "Press a number in an answer to see the passage behind it. Each question stands on its own for now.")),
    talk, form);
  question.focus();
}

async function ask(question, answer, article) {
  let written = "";
  let citations = [];
  for await (const [name, data] of streamed(await request("chat", { method: "POST", body: { question } }))) {
    if (name === "token") answer.textContent = written += data.text;
    if (name === "citations") ({ citations } = data);
    if (name === "error") throw new Error(data.message);
    if (name === "done") {
      const sources = el("div", { className: "sources" });
      answer.replaceChildren(...withMarkers(data.answer, citations, sources));
      article.append(sources);
      return;
    }
  }
  throw new Error("The answer was cut off. Try again.");
}

function withMarkers(text, citations, sources) {
  return text.split(/(\[\d+\])/).map((part) => {
    const citation = citations.find(({ marker }) => part === `[${marker}]`);
    if (!citation) return part;
    const button = el("button", {
      type: "button", className: "marker", "aria-expanded": "false", "aria-label": `Source ${citation.marker}: ${where(citation)}`,
      title: where(citation),
      onclick: () => {
        const open = $(`[data-marker="${citation.marker}"]`, sources);
        if (open) open.remove();
        else sources.append(showSource(citation));
        // The same source can be cited more than once.
        for (const other of button.closest("article").querySelectorAll(".marker")) {
          if (other.textContent === button.textContent) other.setAttribute("aria-expanded", String(!open));
        }
        if (!open) sources.lastElementChild.scrollIntoView({ block: "nearest" });
      },
    }, String(citation.marker));
    return button;
  });
}

function where({ document_name, page_start, section_path }) {
  return [document_name, page_start ? `page ${page_start}` : section_path].filter(Boolean).join(", ");
}

function showSource(citation) {
  return el("div", { className: "source", "data-marker": String(citation.marker) },
    el("strong", { className: "small" }, `${citation.marker}. ${where(citation)}`),
    el("blockquote", {}, citation.passage),
    openButton(citation.document_id, citation.page_start ? `Open at page ${citation.page_start}` : "Download the file", citation.page_start));
}

function openButton(documentId, label, page) {
  return el("button", {
    type: "button", className: "plain small",
    onclick: action(async () => {
      // Opened before asking for the link: browsers block a tab that opens later than the click.
      const tab = window.open("about:blank");
      try {
        const { url } = await api(`documents/${documentId}/file`);
        if (!tab) throw new Error("Your browser blocked the new tab. Allow pop-ups for this site and try again.");
        tab.opener = null;
        tab.location = page ? `${url}#page=${page}` : url;
      } catch (error) {
        tab?.close();
        throw error;
      }
    }),
  }, label);
}

// --- Documents ---

const STATUS = { queued: "Waiting", processing: "Reading…", ready: "Ready", failed: "Failed" };
let refresh = null; // timer that keeps the table up to date

async function documentsPage(page) {
  const list = el("div");
  const upload = el("form", {
    className: "row",
    onsubmit: action(async (form) => {
      const problems = [];
      for (const file of $("input", form).files) {
        const body = new FormData();
        body.append("file", file);
        try {
          const { duplicate } = await api("documents/upload", { method: "POST", body });
          if (duplicate) problems.push(`${file.name} is already here.`);
        } catch (error) {
          problems.push(`${file.name}: ${error.message}`);
        }
      }
      form.reset();
      await showList();
      if (problems.length) notify(problems.join(" "));
    }),
  },
  el("label", {}, "Add PDF or Word files, up to 25 MB each",
    el("input", { type: "file", multiple: true, required: true, accept: ".pdf,.docx" })),
  el("button", { className: "main" }, "Upload"));

  async function showList() {
    clearTimeout(refresh);
    const { items, next_cursor } = await api("documents?limit=100");
    const failures = new Map(await Promise.all(items.filter(({ status }) => status === "failed")
      .map(async ({ id }) => [id, (await api(`documents/${id}/status`)).error?.message])));
    list.replaceChildren(items.length
      ? el("div", { className: "table" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Name", "Pages", "Added", "Status", ""].map((name) => el("th", { scope: "col" }, name)))),
        el("tbody", {}, items.map((item) => showDocument(item, failures.get(item.id))))))
      : el("p", { className: "quiet" }, "No documents yet."),
    next_cursor ? el("p", { className: "quiet small" }, "Showing the newest 100.") : "");
    if (list.isConnected && items.some(({ status }) => ["queued", "processing"].includes(status))) {
      refresh = setTimeout(() => showList().catch((error) => notify(error.message)), 2000);
    }
  }

  function showDocument(item, failure) {
    const remove = el("button", {
      type: "button", className: "plain small bad",
      onclick: action(async () => {
        if (remove.textContent === "Delete") {
          remove.textContent = "Press again to delete";
          return;
        }
        await api(`documents/${item.id}`, { method: "DELETE" });
        await showList();
      }),
    }, "Delete");
    const retry = item.status === "failed" && el("button", {
      type: "button", className: "plain small",
      onclick: action(async () => {
        await api(`documents/${item.id}/reprocess`, { method: "POST" });
        await showList();
      }),
    }, "Try again");
    return el("tr", {},
      el("td", {}, item.filename, failure && el("div", { className: "bad small" }, failure)),
      el("td", {}, String(item.page_count ?? "")),
      el("td", { className: "when" }, new Date(item.created_at).toLocaleDateString(undefined, { dateStyle: "medium" })),
      el("td", {}, STATUS[item.status]),
      el("td", { className: "act" }, retry, openButton(item.id, "Open"), remove));
  }

  page.replaceChildren(el("div", { className: "stack" },
    el("div", {}, el("h1", {}, "Documents"),
      el("p", { className: "quiet" }, "Everyone in your organisation can read these. Their text is sent to Google Gemini, so don't add confidential files yet.")),
    upload, list));
  await showList();
}

// --- Moving around ---

const PAGES = { ask: askPage, documents: documentsPage };

async function route() {
  if (!session.get()) return;
  clearTimeout(refresh);
  const name = location.hash.slice(1) in PAGES ? location.hash.slice(1) : "ask";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.getAttribute("href") === `#${name}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  // Each page draws in its own element, so one that loads slowly can't cover the page opened after it.
  const page = el("main", { id: "page", tabIndex: -1 });
  $("#page").replaceWith(page);
  try {
    await PAGES[name](page);
  } catch (error) {
    notify(error.message);
  }
}

function start() {
  if (!session.get()) return showWelcome();
  $("#welcome").hidden = true;
  $("#welcome").replaceChildren();
  $("#app").hidden = false;
  return route();
}

$("#sign-out").addEventListener("click", action(async () => {
  const { refresh_token } = session.get();
  try {
    await api("auth/logout", { method: "POST", body: { refresh_token } });
  } finally {
    session.clear();
    showWelcome();
  }
}));
addEventListener("hashchange", route);
start();
