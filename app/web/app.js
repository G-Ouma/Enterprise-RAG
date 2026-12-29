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
  startOver(); // the next person to sign in may be someone else
  forgetChoices();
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
let conversation = null; // the one that the next question belongs to

function startOver() {
  conversation = null;
  talk.replaceChildren();
}

// The choice of documents also stays while you visit the Documents page.
const chosen = { document_ids: new Set(), tags: new Set(), date_from: "", date_to: "" };

function chosenFilters() {
  const { document_ids, tags, date_from, date_to } = chosen;
  return { document_ids: [...document_ids], tags: [...tags], date_from: date_from || null, date_to: date_to || null };
}

function forgetChoices() {
  chosen.document_ids.clear();
  chosen.tags.clear();
  chosen.date_from = chosen.date_to = "";
}

function describeChoices(names) {
  const day = (value) => new Date(`${value}T00:00`).toLocaleDateString(undefined, { dateStyle: "medium" });
  const limits = [
    chosen.tags.size && `tagged ${[...chosen.tags].join(" or ")}`,
    chosen.date_from && `dated from ${day(chosen.date_from)}`,
    chosen.date_to && `dated up to ${day(chosen.date_to)}`,
  ].filter(Boolean);
  if (!chosen.document_ids.size && !limits.length) return "";
  return [[...chosen.document_ids].map((id) => names.get(id)).join(", ") || "documents", ...limits].join(" ");
}

// The box where you choose what to search. It fills itself in once the list of documents has loaded.
function chooser() {
  const names = new Map();
  const summary = el("summary");
  const body = el("div", { className: "stack" }, el("p", { className: "quiet small" }, "Loading your documents…"));
  const box = el("details", { className: "chooser" }, summary, body);
  const showSummary = () => (summary.textContent = `Searching ${describeChoices(names) || "all documents"}`);

  const tick = (label, set, value) => el("label", { className: "tick" }, el("input", {
    type: "checkbox", checked: set.has(value),
    onchange: (event) => {
      if (event.target.checked) set.add(value);
      else set.delete(value);
      showSummary();
    },
  }), label);
  const day = (label, name) => el("label", {}, label, el("input", {
    type: "date", value: chosen[name],
    onchange: (event) => {
      chosen[name] = event.target.value;
      showSummary();
    },
  }));

  function fill(documents, more) {
    names.clear();
    for (const { id, filename } of documents) names.set(id, filename);
    const tags = [...new Set(documents.flatMap((document) => document.tags))].sort();
    // What was chosen may have been deleted since.
    for (const id of chosen.document_ids) if (!names.has(id)) chosen.document_ids.delete(id);
    for (const tag of chosen.tags) if (!tags.includes(tag)) chosen.tags.delete(tag);
    body.replaceChildren(
      el("fieldset", {}, el("legend", {}, "Documents"),
        el("div", { className: "ticks" }, documents.map(({ id, filename }) => tick(filename, chosen.document_ids, id))),
        more && el("p", { className: "quiet small" }, "Showing the newest 100.")),
      tags.length ? el("fieldset", {}, el("legend", {}, "Tags (any of these)"),
        el("div", { className: "ticks" }, tags.map((tag) => tick(tag, chosen.tags, tag)))) : "",
      el("fieldset", {}, el("legend", {}, "Date of the document"),
        el("div", { className: "row" }, day("From", "date_from"), day("Up to", "date_to")),
        el("p", { className: "quiet small" }, "Documents without a date are left out if you choose one.")),
      el("button", {
        type: "button", className: "plain small",
        onclick: () => {
          forgetChoices();
          fill(documents, more);
        },
      }, "Search all documents again"));
    showSummary();
  }

  showSummary();
  api("documents?limit=100").then(({ items, next_cursor }) => {
    const ready = items.filter(({ status }) => status === "ready");
    box.hidden = !ready.length;
    fill(ready, Boolean(next_cursor));
  }).catch((error) => notify(error.message));
  return { box, describe: () => describeChoices(names) };
}

// The box with the conversations you had before. It asks for them when you open it.
function earlier(show) {
  const list = el("div", { className: "stack" });
  const add = async (cursor = "") => {
    const { items, next_cursor } = await api(`conversations?limit=20${cursor && `&cursor=${encodeURIComponent(cursor)}`}`);
    if (!cursor) list.replaceChildren(items.length ? el("ul", { className: "earlier" }) : el("p", { className: "quiet small" }, "Nothing yet."));
    $("ul", list)?.append(...items.map(entry));
    if (next_cursor) {
      list.append(el("button", {
        type: "button", className: "plain small",
        onclick: action(async (button) => {
          await add(next_cursor);
          button.remove();
        }),
      }, "Show more"));
    }
  };
  const entry = ({ id, title, updated_at }) => {
    const row = el("li", {},
      el("button", {
        type: "button", className: "plain",
        onclick: action(async () => {
          show(await api(`conversations/${id}`));
          box.open = false;
        }),
      }, title),
      el("span", { className: "quiet small" }, new Date(updated_at).toLocaleDateString(undefined, { dateStyle: "medium" })),
      el("button", {
        type: "button", className: "plain small bad",
        onclick: action(async (button) => {
          if (button.textContent === "Delete") {
            button.textContent = "Press again to delete";
            return;
          }
          await api(`conversations/${id}`, { method: "DELETE" });
          row.remove();
          if (conversation === id) show(null);
        }),
      }, "Delete"));
    return row;
  };
  const box = el("details", {
    className: "chooser",
    ontoggle: () => {
      if (!box.open) return;
      list.replaceChildren(el("p", { className: "quiet small" }, "Loading…"));
      add().catch((error) => {
        box.open = false;
        notify(error.message);
      });
    },
  }, el("summary", {}, "Earlier conversations"), list);
  return box;
}

function askPage(page) {
  const choice = chooser();
  const fresh = el("button", {
    type: "button", className: "plain",
    onclick: () => {
      show(null);
      question.focus();
    },
  }, "New conversation");
  const update = () => {
    fresh.hidden = !talk.childElementCount;
    question.placeholder = talk.childElementCount ? "Ask on, or start a new conversation for something else" : "Ask about your documents";
  };
  // Puts an earlier conversation on the page, or none.
  const show = (found) => {
    startOver();
    if (found) {
      conversation = found.id;
      talk.append(...pastExchanges(found.messages));
      talk.lastElementChild?.scrollIntoView({ block: "center" });
    }
    update();
  };
  const question = el("textarea", {
    required: true, maxLength: 2000, "aria-label": "Your question", 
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
      const only = choice.describe();
      const article = el("article", {}, el("p", { className: "asked" }, asked),
        only && el("p", { className: "quiet small" }, `Only searched ${only}`), answer);
      talk.append(article);
      update();
      article.scrollIntoView({ block: "center" });
      question.value = "";
      try {
        await ask(asked, answer, article);
      } catch (error) {
        article.remove();
        update();
        if (!question.value) question.value = asked;
        throw error;
      }
      question.focus();
    }),
  }, question, el("button", { className: "main" }, "Ask"));
  page.replaceChildren(
    el("div", {}, el("h1", {}, "What do you need to know?"),
      el("p", { className: "quiet" }, "Press a number in an answer to see the passage behind it. You can ask on about an answer.")),
    earlier(show), talk, fresh, choice.box, form);
  update();
  question.focus();
}

async function ask(question, answer, article) {
  let written = "";
  let citations = [];
  let message;
  const body = { question, conversation_id: conversation, filters: chosenFilters() };
  for await (const [name, data] of streamed(await request("chat", { method: "POST", body }))) {
    if (name === "start") {
      message = data.message_id;
      // The person may have opened another conversation in the meantime.
      if (talk.contains(article)) conversation = data.conversation_id;
      if (data.understood_as) answer.before(showUnderstood(data.understood_as));
    }
    if (name === "token") answer.textContent = written += data.text;
    if (name === "citations") {
      ({ citations } = data);
      if (citations.length) answer.append(el("div", { className: "quiet small" }, "Checking this against the documents…"));
    }
    if (name === "error") throw new Error(data.message);
    if (name === "done") {
      article.append(...showAnswer(answer, { ...data, citations, id: message }));
      return;
    }
  }
  throw new Error("The answer was cut off. Try again.");
}

// Fills in the answer, and returns what comes under it.
function showAnswer(answer, { id, answer: text, status, citations, groundedness, unsupported, rating }) {
  const sources = el("div", { className: "sources" });
  answer.replaceChildren(...withMarkers(text, citations, sources));
  return [sources, showCheck({ status, groundedness, unsupported }), rate(id, rating)];
}

function showUnderstood(question) {
  return el("p", { className: "quiet small" }, `Understood as: ${question}`);
}

function pastExchanges(messages) {
  const articles = [];
  for (const message of messages) {
    if (message.role === "user") {
      articles.push(el("article", {}, el("p", { className: "asked" }, message.content)));
      continue;
    }
    const answer = el("div", { className: "answer" });
    const article = articles.at(-1);
    if (message.understood_as) article.append(showUnderstood(message.understood_as));
    article.append(answer);
    if (message.status === "failed") answer.append(el("span", { className: "quiet" }, "This question didn't get an answer. Ask it again."));
    else article.append(...showAnswer(answer, { ...message, answer: message.content }));
  }
  return articles;
}

// "Was this helpful?" After a no, there's room to say what was wrong.
function rate(message_id, rating) {
  const why = el("form", {
    className: "row", hidden: true,
    onsubmit: action(async (form) => {
      await say(-1, form.elements.comment.value);
      why.hidden = true;
      thanks.hidden = false;
    }),
  }, el("label", {}, "What was wrong? (optional)", el("input", { name: "comment", maxLength: 2000 })), el("button", {}, "Send"));
  const thanks = el("span", { className: "quiet small", role: "status", hidden: true }, "Thank you.");
  const say = async (value, comment = null) => {
    await api("feedback", { method: "POST", body: { message_id, rating: value, comment } });
    mark(value);
  };
  const choice = (value, label) => el("button", {
    type: "button", className: "plain small",
    onclick: action(async () => {
      await say(value);
      why.hidden = value > 0;
      thanks.hidden = value < 0;
    }),
  }, label);
  const yes = choice(1, "Yes");
  const no = choice(-1, "No");
  const mark = (value) => {
    yes.setAttribute("aria-pressed", String(value === 1));
    no.setAttribute("aria-pressed", String(value === -1));
  };
  mark(rating);
  return el("div", { className: "rate" }, el("div", { className: "row" }, el("span", { className: "quiet small" }, "Was this helpful?"), yes, no, thanks), why);
}

// Every answer is compared with the passages it cites, after it has been written.
function showCheck({ status, groundedness, unsupported }) {
  if (status !== "answered") return "";
  if (groundedness === null) return el("p", { className: "quiet small" }, "This answer couldn't be checked against the documents just now.");
  if (groundedness === 1) return "";
  if (!unsupported) { // an earlier answer: only how much of it was backed up is kept
    return el("div", { className: "warning", role: "note" },
      el("strong", {}, "Check this before you rely on it"),
      el("p", {}, "The passages behind this answer don't clearly say all of it."));
  }
  return el("div", { className: "warning", role: "note" },
    el("strong", {}, "Check this before you rely on it"),
    el("p", {}, "The passages behind this answer don't clearly say:"),
    el("ul", {}, unsupported.map((statement) => el("li", {}, statement))));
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
    el("blockquote", {}, citation.passage ?? "This passage is no longer there, because the document was read again or deleted."),
    citation.document_id && openButton(citation.document_id, citation.page_start ? `Open at page ${citation.page_start}` : "Download the file", citation.page_start));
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
      for (const file of form.elements.file.files) {
        const body = new FormData();
        body.append("file", file);
        for (const tag of form.elements.tags.value.split(",")) if (tag.trim()) body.append("tags", tag);
        if (form.elements.date.value) body.append("document_date", form.elements.date.value);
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
    el("input", { type: "file", name: "file", multiple: true, required: true, accept: ".pdf,.docx" })),
  el("label", {}, "Tags, separated by commas (optional)", el("input", { name: "tags", type: "text", autocomplete: "off" })),
  el("label", {}, "Date of the document (optional)", el("input", { name: "date", type: "date" })),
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
      el("td", {}, item.filename,
        (item.document_date || item.tags.length > 0) && el("div", { className: "quiet small" }, [
          item.document_date && new Date(`${item.document_date}T00:00`).toLocaleDateString(undefined, { dateStyle: "medium" }),
          ...item.tags,
        ].filter(Boolean).join(", ")),
        failure && el("div", { className: "bad small" }, failure)),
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
