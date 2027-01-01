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

const showDay = (moment) => new Date(moment).toLocaleDateString(undefined, { dateStyle: "medium" });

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
  set: ({ access_token, refresh_token, role, email_confirmed }) => sessionStorage.setItem("session", JSON.stringify({ access_token, refresh_token, role, email_confirmed })),
  clear: () => sessionStorage.removeItem("session"),
};

// Whether to hold an answer back until it has been checked. This browser remembers the choice.
const patience = {
  get: () => localStorage.getItem("wait_for_check") === "yes",
  set: (wait) => localStorage.setItem("wait_for_check", wait ? "yes" : "no"),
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
    if (response.ok) {
      session.set(await response.json());
      showRole();
    }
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
  if (error?.code === "email_not_confirmed") { // this site began to send email after they signed in
    session.set({ ...session.get(), email_confirmed: false });
    showConfirmation();
  }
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

const field = (label, name, type, more) => el("label", {}, label, el("input", { name, type, required: true, ...more }));

// The eye in a password box shows what was typed, or hides it again.
function eye(input) {
  const button = el("button", { type: "button", className: "eye", "aria-label": "Show the password", "aria-pressed": "false", onclick: () => {
    const shown = input.type === "password";
    input.type = shown ? "text" : "password";
    button.setAttribute("aria-pressed", String(shown));
  } });
  return button;
}

function passwordFields(label, isNew) {
  const box = (text, more) => {
    const input = el("input", { type: "password", required: true, autocapitalize: "none", spellcheck: "false", ...more });
    return el("div", { className: "password" }, el("label", {}, text, input), eye(input));
  };
  const boxes = isNew
    ? [box(`${label} (at least 10 characters)`, { name: "password", minLength: 10, autocomplete: "new-password" }),
      box("The same password again", { name: "again", autocomplete: "new-password" })]
    : [box(label, { name: "password", autocomplete: "current-password" })];
  const [first, again] = boxes.map((each) => $("input", each));
  // The browser shows this message itself, and doesn't send the form while there is one.
  const compare = () => again.setCustomValidity(again.value === first.value ? "" : "The two passwords aren't the same.");
  if (again) for (const input of [first, again]) input.addEventListener("input", compare);
  return boxes;
}

// What a form sends. The second password is only for the page to compare.
function filledIn(form) {
  const { again, ...values } = Object.fromEntries(new FormData(form));
  return values;
}

// An admin's invitation link ends in #join=<token>. That part of an address is never sent to a server.
const invitation = () => location.hash.startsWith("#join=") && location.hash.slice("#join=".length);

function showInvitation() {
  $("#app").hidden = true;
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      const body = { token: invitation(), ...filledIn(form) };
      const joined = await api("auth/accept-invitation", { method: "POST", body });
      clearTimeout(refresh);
      startOver(); // someone else may have been signed in here
      forgetChoices();
      session.set(joined);
      history.replaceState(null, "", "#ask");
      route();
    }),
  },
  el("div", {}, el("h1", {}, "You've been invited"),
    el("p", { className: "quiet" }, "Choose a password to ask questions about your organisation's documents.")),
  field("Email your invitation was made for", "email", "email", { autocomplete: "username" }),
  passwordFields("Password", true),
  el("button", { className: "main" }, "Join"),
  el("button", { type: "button", className: "plain", onclick: () => (location.hash = "ask") }, "I already have an account")));
  $("#welcome").hidden = false;
}

function showWelcome(isNew = false) {
  clearTimeout(refresh);
  startOver(); // the next person to sign in may be someone else
  forgetChoices();
  $("#app").hidden = true;
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      session.set(await api(isNew ? "auth/register" : "auth/login", { method: "POST", body: filledIn(form) }));
      route();
    }),
  },
  el("div", {}, el("h1", {}, isNew ? "Create an organisation" : "Sign in"),
    el("p", { className: "quiet" }, "Ask questions about your organisation's documents, and see where each answer comes from.")),
  isNew && field("Organisation name", "organisation_name", "text", { maxLength: 100, autocomplete: "organization" }),
  field("Email", "email", "email", { autocomplete: "username" }),
  passwordFields("Password", isNew),
  el("button", { className: "main" }, isNew ? "Create" : "Sign in"),
  !isNew && el("button", {
    type: "button", className: "plain", onclick: (event) => showForgotten(event.target.form.elements.email.value),
  }, "Forgot your password?"),
  el("button", { type: "button", className: "plain", onclick: () => showWelcome(!isNew) },
    isNew ? "I already have an account" : "Create an organisation instead")));
  $("#welcome").hidden = false;
}

// The browser may offer to fill in a code, but shouldn't correct its spelling.
const codeField = () => field("Code from the email", "code", "text", {
  autocomplete: "one-time-code", autocapitalize: "characters", spellcheck: "false", maxLength: 50, placeholder: "ABCD-EFGH",
});

function showForgotten(known = "") {
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      const email = form.elements.email.value.trim();
      await api("auth/request-password-reset", { method: "POST", body: { email } });
      showReset(email);
    }),
  },
  el("div", {}, el("h1", {}, "Choose a new password"),
    el("p", { className: "quiet" }, "We'll send a code to your email address.")),
  field("Email", "email", "email", { autocomplete: "username", value: known }),
  el("button", { className: "main" }, "Send the code"),
  el("button", { type: "button", className: "plain", onclick: () => showWelcome() }, "Back to signing in")));
}

function showReset(email) {
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      await api("auth/reset-password", { method: "POST", body: { email, ...filledIn(form) } });
      showWelcome();
      $("#welcome [name=email]").value = email;
      notify("Your password is changed. Sign in with the new one.");
    }),
  },
  el("div", {}, el("h1", {}, "Check your email"),
    el("p", { className: "quiet" }, `If ${email} has an account, a code is on its way. It can take a minute, and it may be in your spam folder. The code works for 30 minutes.`)),
  codeField(),
  passwordFields("New password", true),
  el("button", { className: "main" }, "Change the password"),
  el("button", { type: "button", className: "plain", onclick: () => showForgotten(email) }, "Send another code")));
  $("#welcome [name=code]").focus();
}

// A new account enters the code from its email first. Everything else waits until then.
function showConfirmation() {
  $("#app").hidden = true;
  $("#welcome").replaceChildren(el("form", {
    onsubmit: action(async (form) => {
      await api("auth/confirm-email", { method: "POST", body: Object.fromEntries(new FormData(form)) });
      session.set({ ...session.get(), email_confirmed: true });
      route();
    }),
  },
  el("div", {}, el("h1", {}, "Confirm your email"),
    el("p", { className: "quiet" }, "Enter the code we sent to your email address. It can take a minute, and it may be in your spam folder. It works for 30 minutes, so send another one if yours is older.")),
  codeField(),
  el("button", { className: "main" }, "Confirm"),
  el("button", {
    type: "button", className: "plain",
    onclick: action(async () => {
      await api("auth/request-confirmation", { method: "POST" });
      notify("Another code is on its way. The last one no longer works.");
    }),
  }, "Send another code"),
  el("button", { type: "button", className: "plain", onclick: action(signOut) }, "Sign out")));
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
      el("span", { className: "quiet small" }, showDay(updated_at)),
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
  const wait = el("label", { className: "tick" }, el("input", {
    type: "checkbox", checked: patience.get(), onchange: (event) => patience.set(event.target.checked),
  }), "Wait for the check before showing an answer (takes longer)");
  page.replaceChildren(
    el("div", {}, el("h1", {}, "What do you need to know?"),
      el("p", { className: "quiet" }, "Press a number in an answer to see the passage behind it. You can ask on about an answer.")),
    earlier(show), talk, fresh, choice.box, wait, form);
  update();
  question.focus();
}

async function ask(question, answer, article) {
  let written = "";
  let citations = [];
  let message;
  const wait = patience.get();
  const body = { question, conversation_id: conversation, filters: chosenFilters(), wait_for_check: wait };
  for await (const [name, data] of streamed(await request("chat", { method: "POST", body }))) {
    if (name === "start") {
      message = data.message_id;
      // The person may have opened another conversation in the meantime.
      if (talk.contains(article)) conversation = data.conversation_id;
      if (data.understood_as) answer.before(showUnderstood(data.understood_as));
    }
    if (name === "token") {
      if (!written) answer.before(showLabel("unchecked", "Not checked yet", "It's still being compared with your documents."));
      answer.textContent = written += data.text;
    }
    if (name === "citations") {
      ({ citations } = data);
      if (wait && citations.length) {
        answer.replaceChildren(el("span", { className: "quiet" }, "The answer is written. Checking it against your documents before showing it…"));
      }
    }
    if (name === "error") throw new Error(data.message);
    if (name === "done") {
      article.append(...showAnswer(answer, { ...data, citations, id: message }));
      return;
    }
  }
  throw new Error("The answer was cut off. Try again.");
}

// Fills in the answer with its label above it, and returns what comes under it.
function showAnswer(answer, { id, answer: text, status, citations, groundedness, unsupported = [], left_out = [], rating }) {
  const sources = el("div", { className: "sources" });
  $(".label", answer.parentElement)?.remove();
  if (status === "answered") answer.before(showCheck(groundedness));
  answer.replaceChildren(...withMarkers(text, citations, sources));
  return [
    sources,
    unsupported.length ? showProblems("The passages behind this answer don't clearly say:", unsupported) : "",
    left_out.length ? showProblems("This answer leaves something out:", left_out) : "",
    rate(id, rating),
  ];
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

// Every answer is compared with the passages it cites, after it has been written. The label above it says how that went.
function showCheck(groundedness) {
  if (groundedness === null) return showLabel("unchecked", "Not checked", "It wasn't compared with your documents. Read the passages before you rely on it.");
  if (groundedness < 1) return showLabel("doubtful", "Check this first", "Something in it isn't clearly backed up, or is missing.");
  return showLabel("checked", "Checked", "An automatic check found all of it in the passages.");
}

function showLabel(kind, state, meaning) {
  return el("p", { className: `label ${kind}`, role: "status" }, el("strong", {}, state), " ", meaning);
}

function showProblems(heading, problems) {
  return el("div", { className: "warning", role: "note" },
    el("p", {}, heading), el("ul", {}, problems.map((problem) => el("li", {}, problem))));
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
  const canChange = session.get().role !== "viewer";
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
      el("td", { className: "when" }, showDay(item.created_at)),
      el("td", {}, STATUS[item.status]),
      el("td", { className: "act" }, canChange && retry, openButton(item.id, "Open"), canChange && remove));
  }

  page.replaceChildren(el("div", { className: "stack" },
    el("div", {}, el("h1", {}, "Documents"),
      el("p", { className: "quiet" }, "Everyone in your organisation can read these. Their text is sent to Google Gemini, so don't add confidential files yet.")),
    canChange && upload, list));
  await showList();
}

// --- Members ---

const ROLES = { viewer: "Viewer", editor: "Editor", admin: "Admin" };

async function membersPage(page) {
  const link = el("div");
  const list = el("div");
  const roles = (chosen, props) => el("select", props,
    Object.entries(ROLES).map(([value, label]) => el("option", { value, selected: value === chosen }, label)));

  async function invite(email, role) {
    const { invitation_token, expires_at } = await api("members", { method: "POST", body: { email, role } });
    const address = el("input", { readOnly: true, "aria-label": "Invitation link", value: `${location.origin}/#join=${invitation_token}` });
    link.replaceChildren(el("div", { className: "source", role: "status" },
      el("strong", {}, `Send this link to ${email}`),
      el("p", { className: "quiet small" }, `It works once, until ${showDay(expires_at)}, and isn't shown again. Send it only to them: it lets whoever has it join in their place.`),
      el("div", { className: "row" }, address, el("button", {
        type: "button",
        onclick: action(async (button) => {
          address.select();
          try {
            await navigator.clipboard.writeText(address.value);
          } catch {
            throw new Error("Your browser didn't allow copying. Press Ctrl+C to copy the link.");
          }
          button.textContent = "Copied";
        }),
      }, "Copy"))));
    link.scrollIntoView({ block: "nearest" });
    await showList();
  }

  const add = el("form", {
    className: "row",
    onsubmit: action(async (form) => {
      await invite(form.elements.email.value.trim(), form.elements.role.value);
      form.reset();
    }),
  }, field("Email", "email", "email", { autocomplete: "off" }), el("label", {}, "Role", roles("viewer", { name: "role" })),
  el("button", { className: "main" }, "Invite"));

  async function showList() {
    const items = [];
    for (let cursor = ""; cursor !== null;) {
      const found = await api(`members?limit=100${cursor && `&cursor=${encodeURIComponent(cursor)}`}`);
      items.push(...found.items);
      cursor = found.next_cursor;
    }
    list.replaceChildren(el("div", { className: "table" }, el("table", {},
      el("thead", {}, el("tr", {}, ["Email", "Role", "Added", ""].map((name) => el("th", { scope: "col" }, name)))),
      el("tbody", {}, items.map(showMember)))));
  }

  function showMember({ user_id, email, role, joined, created_at }) {
    const role_choice = roles(role, {
      "aria-label": `Role of ${email}`,
      onchange: async () => {
        role_choice.disabled = true;
        try {
          await api(`members/${user_id}`, { method: "PATCH", body: { role: role_choice.value } });
          await renew(); // it may be your own role
          if (session.get().role !== "admin") location.hash = "ask";
          else await showList();
        } catch (error) {
          notify(error.message);
          role_choice.value = role;
          role_choice.disabled = false;
        }
      },
    });
    const word = joined ? "Remove" : "Withdraw";
    const warning = joined ? "Press again to remove them and their conversations" : "Press again to withdraw";
    return el("tr", {},
      el("td", {}, email, !joined && el("div", { className: "quiet small" }, "Invited, hasn't joined yet")),
      el("td", {}, role_choice),
      el("td", { className: "when" }, showDay(created_at)),
      el("td", { className: "act" },
        !joined && el("button", { type: "button", className: "plain small", onclick: action(() => invite(email, role)) }, "New link"),
        el("button", {
          type: "button", className: "plain small bad",
          onclick: action(async (button) => {
            if (button.textContent === word) {
              button.textContent = warning;
              return;
            }
            await api(`members/${user_id}`, { method: "DELETE" });
            link.replaceChildren(); // the link on show may be the one that was withdrawn
            await showList();
          }),
        }, word)));
  }

  page.replaceChildren(el("div", { className: "stack" },
    el("div", {}, el("h1", {}, "Members"),
      el("p", { className: "quiet" }, "Viewers can read documents and ask questions. Editors can also upload and delete documents. Admins can also manage members and see the usage. A new role counts at once, but their page can take up to 15 minutes to show it.")),
    add, link, list));
  await showList();
}

// --- Status ---

async function statusPage(page) {
  const report = el("div", { className: "stack" });

  async function show() {
    const { status, checked_at, parts, queue, uploads } = await api("status");
    const troubled = parts.filter((part) => part.status === "problem").length;
    const share = (part) => (part.failed_share === null ? "No requests" : part.failed_share ? `${(100 * part.failed_share).toFixed(1)}%` : "None");
    report.replaceChildren(
      el("p", { className: status === "ok" ? "label checked" : "label doubtful" },
        el("strong", {}, status === "ok" ? "Everything works" : `${troubled} of ${parts.length} parts ${troubled === 1 ? "has" : "have"} a problem`),
        ` Looked at ${new Date(checked_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}.`),
      el("section", {}, el("h2", {}, "The service"), el("div", { className: "table" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Part", "State", "Failed, last 24 hours"].map((name) => el("th", { scope: "col" }, name)))),
        el("tbody", {}, parts.map((part) => el("tr", {},
          el("td", {}, part.name),
          el("td", {}, part.status === "ok" ? part.detail : el("span", { className: "bad" }, `Problem: ${part.detail}`)),
          el("td", {}, part.counted ? share(part) : ""))))))),
      el("section", {}, el("h2", {}, "Your organisation's uploads"),
        el("dl", {}, [
          ["Waiting", queue.waiting ? `${queue.waiting}, the first since ${new Date(queue.waiting_since).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}` : "0"],
          ["Being read now", String(queue.running)],
          ["Ready in the last 24 hours", String(uploads.ready)],
          ["Failed in the last 24 hours", String(uploads.failed)],
        ].map(([name, value]) => el("div", {}, el("dt", {}, name), el("dd", {}, value))))),
      uploads.failures.length ? el("section", {}, el("h2", {}, "Why uploads failed"), el("div", { className: "table" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Reason", "Caused by", "Files"].map((name) => el("th", { scope: "col" }, name)))),
        el("tbody", {}, uploads.failures.map((failure) => el("tr", {},
          el("td", {}, failure.message), el("td", {}, failure.ours ? "The service" : "The file or your limit"), el("td", {}, String(failure.count)))))))) : "");
  }

  page.replaceChildren(el("div", { className: "stack" },
    el("div", {}, el("h1", {}, "Status"),
      el("p", { className: "quiet" }, "Whether each part of the service works. It is looked at again at most once a minute.")),
    el("div", {}, el("button", { type: "button", onclick: action(show) }, "Look again")), report));
  await show();
}

// --- Usage ---

async function usagePage(page) {
  const report = el("div", { className: "stack" });
  const dollars = (amount, digits = 2) => (0 < amount && amount < 10 ** -digits ? `under $${10 ** -digits}` : `$${Number(amount).toFixed(digits)}`);
  const share = (part, whole) => (whole ? `${part} (${Math.round((100 * part) / whole)}%)` : String(part));
  const time = ({ median, p95 }) => (median === null ? "No answers yet" : `${median.toFixed(1)} s for half of them, ${p95.toFixed(1)} s for 95 in 100`);
  const facts = (title, rows) => el("section", {}, el("h2", {}, title),
    el("dl", {}, rows.map(([name, value]) => el("div", {}, el("dt", {}, name), el("dd", {}, value)))));

  async function show(days) {
    const usage = await api(`usage?days=${days}`);
    report.replaceChildren(
      facts("Questions", [
        ["Asked", String(usage.questions)],
        ["Answered", share(usage.answered, usage.questions)],
        ["Not covered by your documents", share(usage.refused, usage.questions)],
        ["Failed or stopped", share(usage.failed, usage.questions)],
      ]),
      facts("Answers", [
        ["Time to the full answer", time(usage.answer_seconds)],
        ["With the check against the documents", time(usage.checked_seconds)],
        ["Shown with a warning", share(usage.warned, usage.answered)],
        ["Couldn't be checked", share(usage.unchecked, usage.answered)],
        ["Rated helpful", String(usage.helpful)],
        ["Rated not helpful", String(usage.unhelpful)],
      ]),
      facts("Cost", [
        ["In this period", dollars(usage.cost_usd)],
        ["Today", `${dollars(usage.spent_today_usd)} of the daily limit of ${dollars(usage.daily_limit_usd)}`],
      ]),
      usage.days.length ? el("section", {}, el("h2", {}, "By day"), el("div", { className: "table" }, el("table", {},
        el("thead", {}, el("tr", {}, ["Day", "Asked", "Answered", "Not covered", "Failed", "Cost"].map((name) => el("th", { scope: "col" }, name)))),
        el("tbody", {}, usage.days.map((day) => el("tr", {},
          el("td", {}, showDay(`${day.day}T00:00`)),
          [day.questions, day.answered, day.refused, day.failed].map((count) => el("td", {}, String(count))),
          el("td", {}, dollars(day.cost_usd, 4)))))))) : "");
  }

  const period = el("select", {
    onchange: async () => {
      period.disabled = true;
      await show(period.value).catch((error) => notify(error.message));
      period.disabled = false;
    },
  }, [[7, "7 days"], [30, "30 days"], [90, "90 days"], [366, "Year"]].map(([value, label]) => el("option", { value: String(value), selected: value === 30 }, label)));
  page.replaceChildren(el("div", { className: "stack" },
    el("div", {}, el("h1", {}, "Usage"),
      el("p", { className: "quiet" }, "Only totals. Nobody can read a colleague's questions here. Those in conversations that were deleted only count towards the cost. Days start at midnight UTC.")),
    el("label", { className: "period" }, "Last", period), report));
  await show(30);
}

// --- Finding the right page ---

const PAGES = { ask: askPage, documents: documentsPage, members: membersPage, usage: usagePage, status: statusPage };
const ADMIN_PAGES = ["members", "usage", "status"];

function showRole() {
  for (const name of ADMIN_PAGES) $(`nav a[href="#${name}"]`).hidden = session.get()?.role !== "admin";
}

async function route() {
  if (invitation()) return showInvitation();
  if (!session.get()) return showWelcome();
  if (session.get().email_confirmed === false) return showConfirmation();
  $("#app").hidden = false;
  $("#welcome").hidden = true;
  $("#welcome").replaceChildren();
  showRole();
  clearTimeout(refresh);
  let name = location.hash.slice(1) in PAGES ? location.hash.slice(1) : "ask";
  if (ADMIN_PAGES.includes(name) && session.get().role !== "admin") name = "ask";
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

async function signOut() {
  const { refresh_token } = session.get();
  try {
    await api("auth/logout", { method: "POST", body: { refresh_token } });
  } finally {
    session.clear();
    showWelcome();
  }
}
$("#sign-out").addEventListener("click", action(signOut));
addEventListener("hashchange", route);
route();
