# Watercare Chatbot: Copilot instructions

A small AWS app where customers report Watercare faults. Stack: static HTML on S3 + CloudFront, API Gateway HTTP API, one Python 3.12 Lambda, DynamoDB, SES email. Deployed with `deploy.ps1` (PowerShell, Windows) and SAM/CloudFormation (`template.yaml`).

## Project layout
- `chatbot.html`: customer fault form (vanilla JS, no framework, no build step)
- `lambda_function.py`: API Gateway entry point (`lambda_handler`), routing, CORS, rate limiting, body parsing
- `app.py`: report fields, validation, DynamoDB/SQLite storage, SES email
- `test_app.py`: unittest suite (uses a temporary SQLite database)
- `template.yaml`: infrastructure; `deploy.ps1`: build and deploy
- `dashboard.html`: staff dashboard (out of scope unless explicitly asked)
- `packaged.yaml`, `.lambda-package/`, `*.zip`: generated files. Never edit them.

## Commands
- Run tests: `py -3 -m unittest test_app.py`. Run them after every change to `app.py` or `lambda_function.py`.
- Deploy: `.\deploy.ps1` (only when asked). Region is always `us-east-2`.

## Adding or changing a form question (keep ALL of these in sync)
1. `chatbot.html`: add the `<select>`, with `id` and `name` identical.
2. `chatbot.html`: wire show/hide in the relevant `updateSection(...)` mapping. Nested conditional questions must be re-handled in the parent `change` handler.
3. `app.py`: add the field name to `OTHER_FIELDS`. This also creates the SQLite column automatically.
4. `app.py`: add it to `get_required_fields` under the right fault/subtype (and condition, if conditional).
5. `test_app.py`: extend the `cases` list in `test_new_conditional_answers_are_required_and_saved`. Add a test if the question is only conditionally required.
6. `send_email` lists answered fields automatically from `OTHER_FIELDS`. Do not hand-add them.
Dropdown values are kebab-case (`water-leak`), yes/no answers are `yes`/`no`.

## Coding rules
- Python: standard library plus `boto3` only. Keep `requirements.txt` minimal. Follow the existing simple, readable style: plain functions, no classes, no type-heavy abstractions.
- All form values are strings. Never store numbers, `None` or `Decimal` in a report.
- SQL: field names come only from the `FIELDS` constant. Never build SQL from request data. Use `?` placeholders for values.
- Validate on the server. Frontend validation is only a convenience. Every dropdown value must be checked against an allowed set.
- Never log or email secrets. Never put `DASHBOARD_SECRET` in an email, URL or log line.
- Keep the `{% if error %}...{% endif %}` notice string in `chatbot.html` exactly as is. `deploy.ps1` and `lambda_function.py` replace it by exact match.
- Keep the placeholders `__API_URL__`, `__GOOGLE_MAPS_API_KEY__`, `__DASHBOARD_API_URL__` intact. Never hard-code real URLs or API keys.
- Frontend: plain JavaScript (no libraries or build tools), ES2020, and keep CSS in the existing `<style>` block. Text goes in with `textContent`, never `innerHTML`, when it comes from users.
- Browser textareas submit newlines as `\r\n`. Normalise to `\n` before length checks.
- Behaviour rules (email-routed fault types, "other faults" alerts) are business decisions. Don't change their wording or routing without being asked.

## Lambda and AWS rules
- Get the client IP from `requestContext.http.sourceIp`, never from `X-Forwarded-For`.
- A failure to send email must never fail or lose a saved report. Log it and continue.
- Reports save first, then email.
- IAM stays least-privilege. If you add an AWS call, add the matching permission to `template.yaml`, scoped to the specific resource.
- Anything new in `template.yaml` should use the existing `!Sub`/`!Ref` short form.
- PowerShell in `deploy.ps1`: keep `$ErrorActionPreference = 'Stop'`, check `$LASTEXITCODE` after `aws` calls, use `-Encoding UTF8` when reading or writing HTML.

## Email (`send_email`)
- Only for `water` and `wastewater` reports, and only when `SES_ENABLED == "true"`.
- The subject contains the report ID, fault type and subtype. The body contains address, customer details, all answered questions, and fault details.
- Plain text only.

## When making changes
- Make the smallest change that solves the problem. Don't refactor unrelated code or reformat files.
- Don't touch `dashboard.html` unless asked.
- After editing, state which files changed and whether the tests pass.