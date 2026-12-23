# 🧹 Code Cleanup Agent

![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Groq](https://img.shields.io/badge/Groq-f55036)
![Claude](https://img.shields.io/badge/Claude-D97757?logo=anthropic&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)

Upload a project (ZIP, individual files or a folder) - or just paste a few lines of code - and get a code-quality report, concrete
refactorings, a file-by-file review screen, and a cleaned project as a new ZIP. Your original
upload is never modified.

Supported languages: **Python, JavaScript, TypeScript, Java, PHP**.

---

## ✨ Features

| Category | Python | JS / TS / Java / PHP |
|---|---|---|
| Duplicate code blocks (across files) | ✓ | ✓ |
| Repeated logic (structurally identical functions) | ✓ | ✓ |
| Complex functions (cyclomatic complexity) | AST | lexical |
| Long functions, too many parameters | ✓ | ✓ |
| Deep nesting (`elif` / `else if` chains don't count) | ✓ | ✓ |
| Unused imports | pyflakes | conservative usage scan |
| Unused variables | pyflakes | ✓ |
| Naming conventions, unclear names | ✓ | ✓ |
| Missing / swallowed error handling | ✓ | ✓ |
| Mutable defaults, `== None`, globals, wildcard imports | ✓ | |
| Loose equality, `var`, debug output | | ✓ |

For JS, TS, Java and PHP, the analysis runs on text with comments and strings blanked out, so
keywords inside strings or comments are never counted. Unused-import checks lean toward "used":
a name mentioned only in a docblock or annotation counts as used.

---

## 🧠 How It Works

1. **Upload** a `.zip`, files, or a folder.
2. **Scan**: the archive is extracted safely and every supported file is analyzed. Nothing is executed.
3. **Dashboard**: files scanned, issues found, duplicate blocks, complex functions,
   unused imports/variables, suggested improvements, files modified.
4. **Issues**: each issue is explained in plain language, with a way to fix it.
5. **Refactor**:
   - *Rule-based* (no API key needed): removes unused imports, rewriting only the import statement.
   - *AI* (Claude, `claude-opus-5-5`): rewrites the functions with the worst structural problems,
     one function at a time, keeping names, parameters, imports and behavior.
6. **Review**: original vs. proposed code (side by side or as a unified diff), with an
   explanation, a risk rating and the validation results. Accept or reject each change.
7. **Verify** (optional): run the project's tests on the original and the changed copy and
   compare the results test by test.
8. **Download** the cleaned ZIP, a `.patch` file (`git apply`-able) and a Markdown report.

### Safety model

**Uploaded code is untrusted.**
- **ZIP handling** rejects or skips:
  - path traversal (`../`), absolute paths, drive letters and invalid names
  - symlinks and encrypted entries
  - entry-count and total-size limits, plus a per-file size cap
  - compression-ratio checks against zip bombs; the bytes actually written are counted, not the header sizes
- **Excluded folders:** `node_modules`, `vendor`, `.git`, `venv`, `dist`, `build`, etc. are not
  extracted. They are copied unchanged into the output ZIP.
- **No execution during analysis.** Validation uses Python's `ast`/`compile`, pyflakes, and
  `node --check` (which only parses).
- **Every change is validated before you can accept it:**
  - syntax
  - public definitions and signatures preserved
  - no new undefined names
  - bracket balance

  Proposals that fail are marked *invalid* and cannot be accepted.
- **Risk:** each change gets a rating (safe / low / medium / high). Changes rated medium or higher
  are flagged as *could alter existing behavior*.
- **Conflicts:** overlapping changes cannot both be accepted.
- **Tests run only if enabled.** Running tests executes uploaded code, so it is **off by default**.
  Enable it with `CLEANUP_ALLOW_TEST_EXECUTION=1`, preferably inside the provided Docker container.
  Runs use a throwaway copy, an environment without secrets, a timeout, and kill the whole process tree.
  - Supported runners: **pytest**, and **`node --test`** (no dependencies needed).
  - Java/PHP suites and test scripts that need `node_modules` are detected and reported, but not run.
- **Unverified changes are labeled.** If there are no tests, or they can't be run, the UI and the
  report say explicitly that the changes have **not** been verified.

---

## 📁 Project Structure

```
cleanup_agent/
  ingest.py            safe ZIP / file ingestion
  analysis/            python_analyzer (AST), generic_analyzer + cfamily (JS/TS/Java/PHP), duplicates
  refactor/            rule_fixes, ai_refactor (Claude), validate (static checks)
  patching.py          line-range replacements, unified + side-by-side diffs
  testing.py           test detection, isolated before/after runs, comparison
  sessions.py          workflow state, review, output ZIP / patch / report
  app.py               FastAPI routes
web/                   single-page UI (no build step)
samples/messy_shop/    a deliberately messy multi-language demo project
tests/                 agent test suite
```

---

## 🚀 Run Locally

```bash
pip install -r requirements.txt
copy .env.example .env               # then put your free Groq key in .env: GROQ_API_KEY=gsk_...
python -m cleanup_agent              # http://127.0.0.1:8000
```

AI refactoring is optional. Get a free key at https://console.groq.com/keys and set `GROQ_API_KEY`
(in `.env` or the environment). `ANTHROPIC_API_KEY` (Claude) also works; if both are set, Groq is
used unless `CLEANUP_AI_PROVIDER=anthropic`. Without a key you still get the full analysis and the
rule-based fixes.

To clean a small piece of code, paste it into the **"Or paste a few lines of code"** box and click
**Clean code**. You get the cleaned code side by side with the original (changed lines and words
highlighted), a list of what changed and why, and a Copy button - in one step. The language is
auto-detected (or pick it). **Detailed report** opens the full multi-step review for the snippet instead.
Pasted code is limited to 800 lines; upload larger code as a file or ZIP.

Try it with the bundled sample: zip `samples/messy_shop` and upload it.

### Docker

```bash
docker build -t code-cleanup-agent .
docker run -p 8000:8000 -e GROQ_API_KEY -e CLEANUP_ALLOW_TEST_EXECUTION=1 code-cleanup-agent
```

---

## ⚙️ Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GROQ_API_KEY` | — | Enables AI refactoring through Groq (free tier works) |
| `CLEANUP_GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model used for refactoring |
| `ANTHROPIC_API_KEY` | — | Enables AI refactoring through Claude |
| `CLEANUP_AI_PROVIDER` | `auto` | `auto` (Groq first), `groq` or `anthropic` |
| `CLEANUP_AI_MODEL` | `claude-opus-5-5` | Claude model used for refactoring |
| `CLEANUP_AI_EFFORT` | `high` | Effort level for the model |
| `CLEANUP_AI_MAX_FUNCTIONS` | `12` | Functions refactored per batch |
| `CLEANUP_AI_CONCURRENCY` | `4` | Parallel AI requests |
| `CLEANUP_AI_FALLBACKS` | `1` | Server-side fallback if the model declines a request |
| `CLEANUP_ALLOW_TEST_EXECUTION` | `0` | Allow running project tests |
| `CLEANUP_TEST_TIMEOUT_SECONDS` | `180` | Per-suite timeout |
| `CLEANUP_MAX_UPLOAD_MB` / `CLEANUP_MAX_UNCOMPRESSED_MB` | `100` / `500` | Size limits |
| `CLEANUP_MAX_ARCHIVE_ENTRIES` | `20000` | Archive entry limit |
| `CLEANUP_LONG_FUNCTION_LINES`, `CLEANUP_COMPLEXITY_WARN`, `CLEANUP_NESTING_WARN`, `CLEANUP_MAX_PARAMS`, `CLEANUP_DUPLICATE_MIN_LINES` | 50, 10, 4, 5, 6 | Analysis thresholds |
| `CLEANUP_DATA_DIR` | `./data` | Session storage |
| `CLEANUP_SESSION_TTL_HOURS` | `24` | Old sessions are deleted after this |

---

## ✅ Testing

```bash
python -m pytest tests -q
```

The tests cover:
- archive attacks
- analyzer accuracy
- import fixes
- the full workflow, with a fake model, including invalid and signature-breaking proposals
- conflict handling
- output integrity
- a real before/after test run that catches a behavior-changing refactor

---

## ☁️ Deployment

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/nishi-0212/code-cleanup-agent)

`render.yaml` describes the service (Docker, free plan). In Render: **New > Blueprint**, pick this
repository, and paste your `GROQ_API_KEY` when asked. Test execution is disabled on the deployed
service, because it would run uploaded code on the server. Note that anyone who can open a public
deployment can use your Groq quota.

---

## 🔧 Tech Stack

### 🧩 Languages
![Python](https://img.shields.io/badge/Python-blue?logo=python&logoColor=white)
![JavaScript](https://img.shields.io/badge/JavaScript-F7DF1E?logo=javascript&logoColor=white)

### ⚙️ Backend
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![Uvicorn](https://img.shields.io/badge/Uvicorn-499848)
![Pydantic](https://img.shields.io/badge/Pydantic-E92063?logo=pydantic&logoColor=white)

### 🧠 AI & LLMs
![Groq](https://img.shields.io/badge/Groq-f55036)
![Claude](https://img.shields.io/badge/Claude-D97757?logo=anthropic&logoColor=white)

### 🧰 Tools & Deployment
![pyflakes](https://img.shields.io/badge/pyflakes-lightgrey)
![Pytest](https://img.shields.io/badge/Pytest-0A9EDC?logo=pytest&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)
![Render](https://img.shields.io/badge/Render-46E3B7?logo=render&logoColor=white)
