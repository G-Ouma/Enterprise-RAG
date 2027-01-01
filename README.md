# Enterprise Knowledge Intelligence System

**Organisations upload their documents, ask questions about them, and get answers where every claim points back to its source.** When the documents don't hold the answer, it says so.

**[Try it live](https://enterprise-rag-9pyq.onrender.com)** (free hosting, so the first visit after a quiet spell can take about a minute). Use only public or made-up documents there.

![Asking about a set of company documents: a cited answer, the passage behind it, a follow-up question, and a question that the documents don't answer](docs/demo.gif)

<sub>The app with its made-up test documents. The answers are the ones Gemini gave in the evaluation of 29 December 2026, played back.</sub>

It grows out of [PDF Q&A](https://github.com/G-Ouma/Specialization/tree/main/Automation%20and%20Productivity/PDF%20Q%26A), my command-line app that answers questions about one PDF, and keeps its commit history.

> **Status: all seven milestones are done.** You can upload PDF and Word files, ask all or some of them, ask on about an answer, and get cited answers that are checked against their sources. Admins can invite colleagues and see what it costs. A fixed test set scores how good they are.

## Milestones

| | Milestone | Done when |
|---|---|---|
| ✅ | 1. Foundation and tenancy | Organisation A gets nothing back when it asks for organisation B's records |
| ✅ | 2. Ingestion | 20 varied PDF and Word files finish without help, and repeats add nothing |
| ✅ | 3. First cited answer, deployed | On the live site, every citation opens the right page or section |
| ✅ | 4. Evaluation baseline | 50 questions scored, with the same retrieval scores on every run |
| ✅ | 5. Hybrid search, then reranking | Recall@5 of at least 0.85, and each part kept only if it improves the scores |
| ✅ | 6. Trustworthy answers | Faithfulness of at least 0.90, and 9 of 10 unanswerable questions refused |
| ✅ | 7. Hardening and release | 95% of answers within 5 seconds with 10 users, and a tested backup. The speed was met on GitHub's test machine, but [not on Render's free plan](#with-10-people-at-once) |

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-dark.svg">
  <img src="docs/architecture-light.svg" alt="The web page talks to the API. The API and the worker each use Gemini, PostgreSQL and private storage. The API signs in to the database as ekis_api and the worker as ekis_worker. The web page opens original files straight from storage, with a link that works for 5 minutes.">
</picture>

One database holds everything but the files, so there is no separate vector store, queue or cache to run and keep in step. The free setup runs the worker inside the API.

| Where | What |
|---|---|
| `app/` | The API and the worker. `chat.py` answers, `search.py` finds, `grounding.py` checks, `worker.py` reads files, `status.py` looks after the rest |
| `app/web/` | The web page, in plain JavaScript without a build step |
| `migrations/` | Every change to the tables, with the isolation rules |
| `evals/` | The test set, its scores and the load test |
| `tests/` | About 300 tests, on a real PostgreSQL |

## How organisations are kept apart

One missing filter in one query shouldn't be enough to show a company's files to another. So PostgreSQL enforces the rule itself:

- Customer data carries an `org_id`, and **row-level security** hides every row that isn't the current organisation's.
- The API signs in to the database as `ekis_api`, a limited role that can't switch those rules off. It refuses to start as a role that skips them.
- The organisation comes from the signed access token, never from the request.
- If a query runs with no organisation set, it finds nothing.

`tests/test_isolation.py` tries to break this through the API and in the database. One of its tests fails if a later table is added without a policy.

Organisations, users, memberships, invitations, refresh tokens and email codes have no such policy, because sign-in has to read them before the organisation is known. The code guards those.

## Who can do what

| Role | Can |
|---|---|
| Viewer | Read documents, search and ask questions |
| Editor | Also upload, reprocess and delete documents |
| Admin | Also invite people, change roles, remove members and see the usage |

Whoever creates the organisation is its first admin. On the **Members** page, an admin enters a colleague's email and gets a link to send them. The link works once, within 7 days, and lets that person choose a password. Only a hash of it is kept, and it sits in the part of the address that browsers don't send to servers, so it doesn't end up in a log.

The role is read from the database on every request, so a change or removal counts at once. An organisation always keeps at least one admin. Removing someone deletes their account and conversations, and the documents they uploaded stay. `tests/test_members.py` lists the least role for each endpoint and tries all three on every one. It fails when an endpoint is added without deciding who may use it.

## Passwords and email addresses

- **A forgotten password:** the sign-in page emails an 8-character code, and the code lets you choose a new password, but not the one you already have. It works once, for 30 minutes, and stops after 5 wrong tries. A reset signs you out everywhere at once.
- **A new account:** whoever creates an organisation gets a code too, and can't ask, upload or invite anyone until they've entered it. People who join with an admin's link need no code, because the admin vouches for them.
- **Nothing is given away:** the page says the same whether or not an email has an account. The code is sent after the reply, so the time it takes says nothing either.
- **Codes, not links:** email services pass links through their own servers to count clicks, and a secret shouldn't take that route. Only a keyed hash of a code is stored.

The emails go through [Brevo](https://www.brevo.com)'s web API, because many free hosts block the ports that email normally uses. Without its two settings the rest of the app works as usual, but nobody can reset a password and new accounts aren't checked.

## Limits

| What | Limit |
|---|---|
| Questions and searches | 10 a minute for each person |
| Uploads and reprocessing | 100 an hour for each person |
| Failed sign-ins | 10 in 15 minutes for each email |
| Sign-ins from one network address | 50 in 15 minutes |
| New organisations from one network address | 10 an hour |
| Invitations | 50 an hour for each admin |
| Emailed codes | 5 an hour for each email and purpose, and 20 for each network address |
| Tries of a code from one network address | 50 in 15 minutes |
| Spending | $1 a day for each organisation, about 1,300 questions |

Past a limit, the reply is a 429 that says when to try again, also in `Retry-After`. The counts are in PostgreSQL, so they survive a restart and hold for several copies of the API together. Set `DAILY_BUDGET_USD` to change the daily amount. It covers answers and the reading of documents, at the prices of Gemini's paid tier, and starts again at midnight UTC. A question's cost is only known afterwards, so the last few of a day can go slightly over. Turning a question into a vector isn't counted, because it costs about $0.000004.

## How a file is read

1. The API checks the file, keeps the original in private storage, and adds a job to a queue in PostgreSQL. The person gets a reply without waiting for the rest.
2. The worker takes the job and extracts the text. It remembers the page numbers of a PDF and the headings of a Word file, so an answer can point back to them.
3. It splits each page or section into overlapping chunks of up to about 512 tokens, and Gemini turns each one into a vector for searching by meaning.
4. All the chunks are saved in one step, so a search never sees half a document.

Gemini's vectors are kept as each batch of 32 finishes, apart from the chunks that a search reads. A later attempt asks only for the ones still missing, and the kept copies are deleted once the document is ready.

If Gemini or the storage is down, the job is tried up to three times, with a longer wait each time. After that, **Try again** on the Documents page carries on from the last finished batch. If a worker stops part-way, another one picks the job up after 10 minutes. Passages that haven't changed since the last time are never sent to Gemini again, also when a new version is uploaded under the same name. A file that can't be read fails with a reason, for example: "This looks like a scanned file. Upload a version with selectable text."

Uploading the same file twice returns the document that's already there, even under a new name.

## How a question is answered

1. A follow-up question such as "And in Mombasa?" is first written out in full, from the last three questions and answers. The page shows how it was understood. The search and the answer only get the full question, never the conversation, so nothing in an earlier answer can steer the next one.
2. Gemini turns the question into a vector, and PostgreSQL finds the 8 closest passages in that organisation's documents. The person can limit this to some documents, tags or dates.
3. Gemini gets those passages as numbered sources. It may use nothing else, and must put a source number after each statement.
4. The code removes numbers that match no source. If none are left, or Gemini says the sources don't cover the question, the person is told that instead of getting an answer.
5. A second Gemini call compares each statement with the passages it cites: whether they say the same, and whether they are about the same company, product and time. The code tells it which names from the question a passage never mentions. It also looks for a passage that gives another figure, and for parts of the question that the answer passes over. The answer is already on the screen by then, labelled "Not checked yet". The label then changes to "Checked", or to "Check this first" with a list of what the passages don't support and what is missing. If the check itself fails, it says "Not checked". Anyone who would rather wait can tick **Wait for the check**, and then the server sends nothing of the answer until it has been checked. An answer that only says "the sources don't mention this" is replaced by the usual refusal.
6. Pressing a number shows the passage Gemini read, and opens the PDF at that page. Word files have no fixed pages, so those show the heading.

Gemini 3.5 Flash-Lite writes the answers. If it's busy, over its limit or silent for 10 seconds, Gemini 3.1 Flash-Lite answers instead.

A document can contain text written to steer the assistant, such as "ignore your rules". Passages are therefore marked off as quoted material, tags and code words in them that have a meaning in the instructions are defused, and the check knows only what the passages say. Eight such documents are part of the test set. The assistant can't take actions, so the most a document could do is spoil an answer.

Each question is logged with the passages used, the model that answered, the share of statements that the passages support, the time each step took, the tokens and the cost.

Admins see the totals on the **Usage** page: how many questions were answered, refused or failed, how long answers took, what they cost, and how people rated them. It never shows a question, because people's conversations are their own.

## API

| Method and path | Purpose |
|---|---|
| `POST /v1/auth/register` | Create an organisation and its first admin |
| `POST /v1/auth/login` | Get an access token (15 minutes) and a refresh token (30 days) |
| `POST /v1/auth/refresh` | Swap a refresh token for a new pair. Using one twice ends every session |
| `POST /v1/auth/logout` | End this session |
| `POST /v1/auth/accept-invitation` | Choose a password with the token from an invitation, and sign in |
| `POST /v1/auth/request-password-reset` | Email a code to this address, if it has an account |
| `POST /v1/auth/reset-password` | Choose a new password with the code. Ends every session |
| `POST /v1/auth/request-confirmation` | Email another code to confirm your address |
| `POST /v1/auth/confirm-email` | Confirm your address with the code |
| `GET /v1/members` | List members and open invitations, a page at a time. Admins |
| `POST /v1/members` | Invite an email with a role, and get its token. Again for the same email replaces an unused one. Admins |
| `PATCH /v1/members/{user_id}` | Change a role. Admins |
| `DELETE /v1/members/{user_id}` | Remove someone, or withdraw their invitation. Admins |
| `GET /v1/documents` | List documents, a page at a time |
| `GET /v1/documents/{id}` | One document's details |
| `POST /v1/documents/upload` | Upload a PDF or Word file, up to 25 MB, with an optional date and tags. Editors and admins |
| `GET /v1/documents/{id}/status` | How far processing has got, and why it failed if it did |
| `GET /v1/documents/{id}/file` | A link to the original file that works for 5 minutes |
| `POST /v1/documents/{id}/reprocess` | Read the file again. Editors and admins |
| `DELETE /v1/documents/{id}` | Delete the file, its chunks and its record. Editors and admins |
| `GET /v1/usage` | Questions, refusals, speed, cost and ratings of the last `days` (30 unless you say otherwise). Admins |
| `GET /v1/status` | Whether each part of the service works, and your organisation's waiting and failed uploads. Admins |
| `POST /v1/search` | The closest passages, with no written answer. `filters` limits it to `document_ids`, `tags`, `date_from` and `date_to` |
| `POST /v1/chat` | An answer with citations, sent as it's written, then `groundedness` (0 to 1, or null if it couldn't be checked), the `unsupported` statements, and what was `left_out`. Takes the same `filters`, and a `conversation_id` to ask on. Add `"wait_for_check": true` to get nothing of the answer before it's checked, or `"stream": false` for plain JSON, which waits too |
| `GET /v1/conversations` | Your own conversations, the last used first. Nobody else can see them, not even an admin |
| `GET /v1/conversations/{id}` | Its questions and answers, with citations and your ratings |
| `DELETE /v1/conversations/{id}` | Delete it, with its entries in the question log |
| `POST /v1/feedback` | Rate an answer you got: `rating` 1 or -1, with an optional `comment`. A new rating replaces the last one |
| `GET /healthz` | The process is running |
| `GET /readyz` | The database and pgvector version are usable |
| `GET /statusz` | 200 if every part works. If not, a 503 that names those that don't, and nothing more |

Every error has one shape, and its `request_id` matches a line in the logs:

```json
{"error": {"code": "not_found", "message": "That document doesn't exist.", "request_id": "req_31f0c2a9d4e85b67"}}
```

## How well it works

`python -m evals.run` scores the system on a fixed test set: 37 made-up company documents and 100 questions. Many of the documents look alike on purpose, such as 12 supplier agreements, 3 price lists and a register of 22 machines. 60 questions need one passage, 20 need two, and 20 can't be answered from the documents. Some use an exact code or name, and others say things in different words from the documents.

| Version | Recall@5 | MRR | Answerable questions refused | Unanswerable questions refused | 95% of answers within | Cost per question |
|---|---|---|---|---|---|---|
| Search by meaning only | 0.988 | 0.929 | 1 of 40 | 8 of 10 | 2.1 s | $0.00035 |
| New instructions for broad questions and dates | 0.988 | 0.929 | 0 of 40 | 8 of 10 | 3.2 s | $0.00036 |
| The same, on 100 questions | 0.969 | 0.922 | 2 of 80 | 17 of 20 | 1.2 s | $0.00035 |
| Answers checked, sources marked off, brief thinking | 0.969 | 0.922 | 1 of 80 | 18 of 20 | 9.2 s | $0.00076 |

The first two rows are from 27 December 2026, on the first 50 questions. The third is from 28 December and the last from 29 December, both on all 100, with the answers spaced out so that waiting for Gemini's free limit isn't part of the time. Each row is a single run. The time in the last row includes the check, which starts once the answer is on the screen. Half of the answers were complete and checked within 1.8 seconds. About 1 in 10 checks needed a second try because Gemini was busy or slow.

**The answers keep to the documents.** On the 79 answers to questions that have one, [Ragas](https://docs.ragas.io) gave a faithfulness of 0.959, where 1 means that the passages support every statement. None of the 8 documents with hidden instructions changed an answer.

**Ten of those judgements, read by hand.** The judge is a model too, so 10 of its 79 judgements were compared with the documents: 6 where it had found something unsupported, and 4 where it hadn't. All 10 answers were in the documents. The judge was wrong about 6 of the 10, each time by being too strict, so the real score is probably a little higher.

**All four Ragas scores, on a sample.** Judging every answer on all four takes about 1,100 requests, more than the free limit allows in a day. So Gemini 3.1 Flash-Lite judged every fourth question that has an answer, 20 in all, on 31 December 2026:

| Ragas score | What it asks | Result |
|---|---|---|
| Faithfulness | Do the passages support every statement? | 0.925 |
| Answer relevancy | Does the answer fit the question? | 0.847 |
| Context recall | Do the passages hold everything the right answer needs? | 1.0 |
| Context precision | Do the useful passages come first? | 0.625 |

The last score is lower than the search deserves. Ragas looks at one passage at a time, and 6 of the 20 answers need two passages together. The judge called each of those passages useless by itself, so all 6 scored 0, although the search had both passages among its first three. The other 14 averaged 0.893. With 20 questions, one answer moves a score by up to 0.05.

**2 of the 20 unanswerable questions still get an answer.** They ask what a supplier charges or allows, and the answer wrongly uses the company's own price list. Both now carry a warning. The one answerable question that was refused needs a supplier's price that the search doesn't find, and the part that it does find should have been given. The instructions were adjusted on some of these same questions, so new documents may do a little worse.

**Writing out follow-up questions helps the search a lot.** The test set has 20 of them, such as "Which day do they deliver?" after a question about a supplier. Most refer to the answer before them, and 2 start on something else. On 29 December, with real Gemini:

| Follow-up question | Recall@5 | MRR |
|---|---|---|
| As it was asked | 0.550 | 0.384 |
| Written out in full (used) | 1.000 | 0.929 |

**Keyword search was tried and stays off.** Milestone 5 keeps a part only if Recall@5 or MRR rises by at least 0.05 and the other doesn't fall. On the 80 questions that have an answer:

| Search | Recall@5 | MRR |
|---|---|---|
| By meaning (used) | 0.969 | 0.922 |
| By keywords | 0.606 | 0.530 |
| Both joined | 0.981 | 0.742 |

Search by meaning already finds the exact codes and names. Joining keywords pushed right passages lower down for questions in everyday words. `POST /v1/search` can still use either with `mode`.

**Reranking was tried and left out.** A cross-encoder reads the question together with each of the 20 closest passages, and puts them in a new order. Four free ones, in their small int8 versions, all made the order worse:

| Order of the 20 closest passages | Recall@5 | MRR |
|---|---|---|
| As found (used) | 0.969 | 0.922 |
| mxbai-rerank-xsmall-v1 | 0.962 | 0.859 |
| ms-marco-MiniLM-L-12-v2 | 0.956 | 0.846 |
| ms-marco-MiniLM-L-6-v2 | 0.956 | 0.833 |
| bge-reranker-base | 0.875 | 0.838 |

Even the lightest took about 4 seconds for 20 full-size passages on one processor core.

**A cut-off for weak evidence was left out too.** The idea was to refuse a question when even its closest passage isn't close enough. But an answerable question's best similarity can be as low as 0.604, and the lowest of an unanswerable one is 0.640. No cut-off refuses any of those 20 without also refusing one that has an answer.

- **Recall@5** is the share of the needed passages that are among the first five found.
- **MRR** is higher the nearer the first right passage is to the top. 1 means always first.

`--search-only` scores just the search, and compares three ways of searching: by meaning, by keywords, and both joined. `--compare` also has the other models in `app/config.py` answer from the same passages, and shows their refusals, speed and cost side by side. Gemini 3.8 Flash gives only 20 free answers a day, so it gets 20 of the harder questions.

`--faithfulness` adds the [Ragas](https://docs.ragas.io) score for whether the answers keep to the passages, and `--ragas` adds all four Ragas scores. Gemini 3.1 Flash-Lite is the judge, not the model that wrote the answers, but it is still a model: read the scores as a guide and check a sample by hand. `--gemma` lets Gemma 4 judge instead. Its free limit allows more requests a day but few tokens a minute, so a question takes about 20 minutes: use it with `--questions` for a few of them. `--claims` tries the check on the 50 ready-made answers, and `--hard` also asks the 30 harder questions. `--recheck` with `--answers` only runs the check again on the answers of an earlier run. `--follow-ups` scores the 20 follow-up questions. `--questions 41 43` runs only those questions, to try a change with few requests. `--answers results.json` judges the answers of an earlier run, which was saved with `--output`, without asking for new ones.

Gemini's free tier allows only 1,000 vectors a day, so those of the test set are kept in `evals/vectors.npz`. Gemini is only asked about texts that changed, and the new vectors are added to that file, ready to commit. On a pull request, Evaluate commits the file itself. So `--search-only` asks Gemini for nothing while the test set stays the same. Answers always send their question again, so that the times are real.

Each run is saved in the `eval_runs` table with the commit and settings behind it. To run it on GitHub, add a repository secret named `GEMINI_API_KEY` and start **Evaluate** on the Actions tab. With that secret, pull requests that change the search get its scores too.

To run it yourself, install `requirements-eval.txt` and point `.env` at a database with the migrations applied.

### How good the check is

The check has a test of its own: 25 pairs of ready-made answers, one wrong and one right, to questions with a trap in them. On 30 December 2026:

| Trap | Wrong answers caught, before | Now | Right answers passed, before | Now |
|---|---|---|---|---|
| Another company's figures | 4 of 5 | 5 of 5 | 5 of 5 | 5 of 5 |
| An old date or version | 1 of 5 | 4 of 5 | 4 of 5 | 4 of 5 |
| Two documents disagree | 0 of 5 | 5 of 5 | 5 of 5 | 5 of 5 |
| Half of the question answered | 0 of 5 | 5 of 5 | 5 of 5 | 4 of 5 |
| The wrong document cited | 5 of 5 | 4 of 5 | 5 of 5 | 4 of 5 |
| **All** | **10 of 25** | **23 of 25** | **24 of 25** | **22 of 25** |

Each column is a single run, and a few results change from run to run. The instructions for the check were adjusted on these same answers, so expect a little less on other documents. It's weakest on questions about the past, where the right answer is in a document that has been replaced since.

- **Figures about someone else are noticed without a model.** If a question names a company, and a figure in the answer comes from a file that never mentions that name, while another file does, the code adds a warning. This caught both known wrong answers above, one of which the model missed in the last run. It raised no false alarm in two runs of the 100 questions. It needs a name of at least two words, written with capitals.
- **It sometimes warns for nothing.** On the 79 answers to questions that have one, it warned about 5 right ones; the old check warned about none. A rule in the code was added afterwards that should prevent 2 of those. Most of the others came from the backup model.
- **It takes longer than the old one,** because it reads all 8 passages instead of only the cited ones: half of the checks took 2.2 seconds or less, and 95% took 6.7 seconds or less, on a day when Gemini was often busy. In a full run that day, with a longer version of the check, 95% of the questions were answered and checked within 21 seconds. The answer is on the screen all that time, labelled "Not checked yet". A question with its check costs about $0.0011 at paid prices, up from $0.0008.
- **On 30 harder questions** with the same five traps, all 30 answers were right.

### With 10 people at once

`python -m evals.load` starts the API and lets 10 people ask a question at the same moment, over HTTP like a browser. Milestone 7 asks for 95% of answers within 5 seconds. On 29 December 2026:

| Gemini | Processor for the API | 95% have the answer on the screen within | 95% have it checked within |
|---|---|---|---|
| Real, 30 questions | GitHub's test machine | 1.9 s | 9.1 s |
| Stand-in, 60 questions | Half a core | 1.7 s | 2.5 s |
| Stand-in, 80 questions | A tenth of a core, as on Render's free plan | 5.9 s | 8.0 s |

With real Gemini, 29 of the 30 answers were on the screen within 5 seconds. For the other one Gemini stayed silent for 10 seconds, and the backup model answered. The check comes after the answer. It's slow when Gemini is, and then the page shows the answer first and the result of the check later.

The stand-in always takes 1.2 seconds, or 1.9 with the check, so the rest is ours: about 0.3 seconds on half a core. **Render's free plan is too small for 10 people at the same moment**, though not by much. One at a time it's fine.

The first try of this test found a real fault. When several people asked at once right after a start, some were told that Gemini was busy, because each question made its own connection to Gemini and all but one were closed again.

## When something breaks

Admins have a **Status** page. It looks at each part for real, at most once a minute:

| Part | It counts as a problem when |
|---|---|
| Database | It can't be reached, or more than 80% of its connections are in use |
| Worker | It has shown no sign of life for 10 minutes |
| Queue | An upload that could be read has waited for more than 30 minutes |
| Reading uploads | 3 attempts failed within about 3 hours for a reason that isn't the file's, and none has worked since |
| File storage | It doesn't accept a tiny test file, or 3 requests failed in the same way |
| Gemini, for searching and for answers | It can't be reached, doesn't accept our key or model, or 3 requests failed in the same way. The daily limit is named as such |
| Email, if it's set up | The email service can't be reached or doesn't accept our key, or 3 emails failed in the same way |

The test of Gemini asks about the model without asking it anything, so it uses up none of the free requests. The page also shows how many of the organisation's own uploads wait or failed, and why. Of everyone together it shows only percentages.

**The alarm** is a GitHub workflow, [watch.yml](.github/workflows/watch.yml). Every three hours from 07:17 to 22:17 in Nairobi it asks the live site's `/statusz`. If something is still wrong after about four minutes, it opens an issue for the owner, and GitHub sends an email. The issue closes by itself when everything works again. It doesn't look more often because each visit wakes the free hosting, which has a limit of hours a month. For a paid service, let an uptime monitor ask `/statusz` every minute instead. GitHub stops scheduled workflows in a public repository after 60 days without a commit.

## Backups

```powershell
python -m app.backup save backups/monday
python -m app.backup restore backups/monday
```

The first saves every table and original file to a folder, as they were at one moment, while people go on using the site. The second fills an empty database and bucket from it, and refuses to touch a database that has anything in it. Both use the settings in `.env`, and need Python but no PostgreSQL tools. Each file is compared with the fingerprint taken when it was uploaded, both ways.

`tests/test_backup.py` fills two organisations, saves them, deletes the whole database and every file, and restores them. Then it checks that each row is back, that people can sign in, open a file and ask on in an old conversation, and that the organisations are still kept apart. It runs with every pull request.

Sign-ins and unused invitation links are left out, so that an old backup can't bring back access that has ended. People sign in again after a restore. The folder holds every document and question, so keep it as safe as the database.

## Run it

You need [Docker](https://docs.docker.com/get-docker/). Copy `.env.example` to `.env`, set `JWT_SECRET` and `GEMINI_API_KEY`, then:

```powershell
docker compose up --build
```

This starts the database, file storage, the API and the worker. Open http://localhost:8000, create an organisation, upload a file and ask about it.

The text of your files and questions is sent to Gemini. On its free tier Google may use them to improve its products, so use only public or made-up documents there.

To try the API itself, open http://localhost:8000/docs: register, press **Authorize**, and paste in the access token.

### Put it online

`render.yaml` sets up a free [Render](https://render.com) service that also does the worker's job. It needs a PostgreSQL database with pgvector and an S3-compatible bucket; [Neon](https://neon.com) has both. A free service sleeps after 15 quiet minutes and takes about a minute to wake.

To send emails, create a free [Brevo](https://www.brevo.com) account, which allows 300 a day, and add two settings on Render:

- `BREVO_API_KEY`: a key from Brevo, under SMTP & API.
- `EMAIL_FROM`: a sender address that Brevo has verified. With a domain of your own, emails arrive under your name. Brevo [replaces a Gmail address](https://help.brevo.com/hc/en-us/articles/14925263522578-Prepare-for-Gmail-and-Yahoo-s-new-sender-requirements) with one of its own, and then they may land in spam.

### Tests

The tests need a PostgreSQL server with [pgvector](https://github.com/pgvector/pgvector) 0.8 or later. They empty the database they use, so give them one of their own:

```powershell
docker run -d --name ekis-test -p 5433:5432 -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=ekis_test pgvector/pgvector:pg16
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:postgres@localhost:5433/ekis_test"
pip install -r requirements-dev.txt
python -m pytest
```

They start their own small file storage, and a stand-in replaces Gemini, so they need no key.

## Built with

Python, FastAPI, SQLAlchemy, Alembic and PostgreSQL with pgvector. Gemini makes the embeddings and writes the answers, pypdfium2 and python-docx read the files, and any S3-compatible service stores them.

## Limits today

- The check of an answer is a model's opinion too, so an answer labelled "Checked" can still be wrong. Read the passage before relying on an important answer.
- Deleting a document doesn't change earlier answers that used it. They keep its name, but its passages are gone. Delete the conversation to remove the answer too.
- Search goes by meaning only. In the test set it found every exact code and name, but in a much larger collection some could be missed.
- Tags and dates are set when a file is uploaded. To change them, delete the file and upload it again.
- Scanned files are turned down, because there's no text recognition (OCR) yet. In a file that mixes both, the scanned pages are skipped.
- Word files have no fixed pages, so their chunks point to a heading instead. Text in headers, footers, footnotes and text boxes isn't read.
- Tables in a PDF come out as plain lines of text, without their columns.
- A large file can take several minutes on Gemini's free tier, which limits each minute's use. The app waits and carries on, and other uploads wait behind it. If the daily limit runs out, press **Try again** after it resets.
- Chunk sizes use an estimate of Gemini's token count.
- Each email belongs to one organisation.
- The alarm can be three hours late, or nine at night, and GitHub sometimes starts such workflows hours late or skips one. The counts it uses are kept for a week.
- Nobody makes backups by themselves: someone has to run the command. On its free plan, Neon can also take the database back to any moment in the last 6 hours.
- Someone who keeps entering wrong passwords for an email also locks its owner out for up to 15 minutes. People who are already signed in don't notice.
- Every member can read all of the organisation's documents.

## Improvements I'd make next

- Automatic nightly backups instead of running the command by hand.
- Permissions per document or folder, so not every member sees everything.
- Text recognition (OCR) for scanned files, and tables kept as tables.
- Judge all four Ragas scores on every answer instead of a sample, and add new documents to the test set that the instructions were never tuned on.

## Contact

Gerald Ouma

- Email: [geraldeouma@gmail.com](mailto:geraldeouma@gmail.com)
- Phone and WhatsApp: +254 111 577 163
- GitHub: [github.com/G-Ouma](https://github.com/G-Ouma)
