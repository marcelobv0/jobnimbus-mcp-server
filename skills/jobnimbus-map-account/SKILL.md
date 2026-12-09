---
name: jobnimbus-map-account
description: Onboarding interview that teaches Claude one business's JobNimbus account (workflows, stages, custom fields, naming and note conventions, business rules) and saves the result as a personal skill called jobnimbus-profile, so later chats understand the account without re-explaining. Use right after jobnimbus-setup, and whenever the user says "teach Claude my JobNimbus", "map my account", "learn my pipeline/fields", "create or update my JobNimbus profile", or when Claude keeps misreading their custom fields, stages or terms, even if they never say "profile".
---

# Map a JobNimbus account into a personal profile

Interview the user, then write a personal skill (`jobnimbus-profile`) that records how their business uses JobNimbus: processes, stage meanings, what each custom field means, conventions and rules. Claude loads it automatically on later JobNimbus questions. The server only knows field names; the profile adds the meaning.

## Ground rules

- **Interview, do not hand over a form.** One group at a time, at most four questions, and propose answers from the data first so the user only corrects. "Skip" and "I don't know" are fine: record them as unknown.
- **Use their words.** Keep their abbreviations and names for things. Do not tidy away jargon you do not understand; ask.
- **Read-only.** Mapping uses only read tools. Never call a write tool, even for a test.
- **Privacy.** The profile holds business details (stage names, field meanings, rules, maybe vendors) and stays on their computer in `~/.claude/skills`. It is a personal file: do not commit it to a public repo or share it. The API key never goes in it. Do not copy customer names, addresses, phone numbers or other personal data you see in sampled jobs into the profile; rules about named customers or vendors are fine only when the user dictates them.
- **Tools needed.** The `jobnimbus_*` tools must be available. If not, run `jobnimbus-setup` first, or use the `describe-account` path in Step 1.
- Without a shell or file tools (Claude Desktop chat), give exact commands for the user to paste and say what you need back.

## Step 1: Load the account

1. Call `jobnimbus_get_account_schema`. Alternative when the tools are unavailable or the user prefers: the user runs
   ```
   uvx jobnimbus-mcp-server describe-account --out ~/Desktop/jobnimbus-account.md
   ```
   and attaches or pastes the file (with a shell, run it yourself and read the file). It lists workflows, statuses, custom fields (display name, cf key, type, dropdown options, required/hidden flags, how many recent jobs have a value), task, activity and file types, and users.
2. Find which custom fields really have data. `describe-account` shows counts. With only the schema, sample a few recent jobs: `jobnimbus_search_jobs` with `fields` set to candidate fields, or `jobnimbus_get_job` on 3 to 5 jobs. Fields with no data are probably unused: do not ask about them.
3. Summarize in about 15 lines: each workflow with its statuses in order, the custom fields that have data (grouped by theme, such as permitting, utility, financing), task types, and users' roles if clear. Ask "Does this match how you work?" before going on.

## Step 2: Processes

Ask:
- Which processes do you want Claude's help with? Offer examples: permitting, interconnection, collections, scheduling, material ordering, warranty follow-up.
- Who uses them day to day (office admin, project manager, sales rep) and what do they ask most often?
- What does a good day look like for each (for example "no permit sits more than a week")?

Pick the one or two most important processes and map them fully; offer to add the others in a later run. For a very small account, one pass may cover everything.

## Step 3: Pipeline and stages

For each process, propose from the schema and let the user correct:
- Which workflow(s) it lives in (jobs, contacts, or both).
- Which statuses belong to it, in order, plus loops and rework paths (for example "Permit Revision" going back to "Permitting").
- What "done" means for each stage: the event or field that lets a job move on.
- How many days in the stage count as stuck. Calibrate with data: call `jobnimbus_list_stale_jobs` (workflow, statuses, days) and `jobnimbus_count_jobs_by_status` and say "At 10 days, 14 jobs in Permitting would show as stuck. Too many, too few?" Adjust until it feels right. Counts are enough; no need to show customer names.
- Closing statuses: won, lost, cancelled, archived. Compare them with the schema: JobNimbus marks some statuses closed or archived, and `jobnimbus_list_stale_jobs` leaves only those out by default. A finished status the account doesn't mark (for example "Completed") still shows up as stuck, so record the list of open statuses to pass as `statuses` for stuck-job questions.

## Step 4: Fields

1. **Propose candidates.** Match custom field names and dropdown options against each process (for example "Permit ...", "Utility ...", "Inspection ...") and show a short list. Ask the user to add or remove fields. List the remaining fields with data as "not used by these processes", without discussing each.
2. **For each chosen field, ask in one message:**
   - What does it mean in your business?
   - Units or format (kW or watts, MM/DD/YYYY, "city name only", currency)?
   - Quirks: values that mean "unknown" (blank, `TBD`, `N/A`, `0`), a number split across two fields, the same fact stored in two places, a field used only on one workflow. JobNimbus stores unset numbers as 0, so ask whether 0 is ever a real value.
   - May Claude update it: **Yes**, **Ask first**, or **Never**?
   - Allowed values: for dropdowns take the options from the schema and confirm; for free text ask for the pattern (for example `PRM-` plus six digits).
3. **Check with real values.** Sample about ten recent values with `jobnimbus_search_jobs` (`fields` set) and point out oddities: "I see `TBD`, `n/a` and blank in Permit Number. Do all mean not yet issued?"
4. **Standard fields they rely on:** sales rep, owners, lead source, job type, address or county, created date, status-change date. Ask what each means in practice (for example, "owner" is the project manager, not the salesperson).
5. If any field is marked Yes or Ask first and the `fields` write kind is not enabled, tell them: run `uvx jobnimbus-mcp-server configure --show`, then `configure --writes <current kinds>,fields`, and restart or reconnect. The profile records their intent; the server settings are what actually allow writes.

## Step 5: Conventions

- **Notes:** style and template (for example `[Permitting] what happened, next step, date`), level of detail, who reads them, language.
- **Tasks:** which task type for which situation, usual due dates (for example "follow-up in 2 business days"), who tasks go to, and who to name or tag in notes. Ask whether Claude should check `jobnimbus_list_tasks` before creating one to avoid duplicates.
- **Naming:** how they refer to jobs ("the Maple Street job", job number, customer last name) and anything unusual about job names or numbers.

## Step 6: What else should I know?

Make this a visible, separate step. Say that this is the most valuable part and offer example questions as a menu; they can answer any:
- Business rules: "No install gets scheduled before the permit is approved." "Jobs over a set value need manager sign-off."
- Abbreviations and jargon the account uses, and what they stand for.
- Customers, vendors, lenders, utilities or cities that need special handling.
- Things Claude must never do: change status, contact customers, touch jobs owned by a certain person, edit certain fields.
- How you measure success: days from permit to install, collections aging, number of stuck jobs.
- Seasonal patterns, known data problems, things that confuse new hires.

Write the answers into the profile close to their own words, grouped under short headings, without summarizing away detail. Keep asking "Anything else?" until they say no.

## Step 7: Draft, test, show

1. Read `references/profile-template.md` and fill it. Write "Not discussed" for sections you did not cover; do not invent. The frontmatter `description` must name the business and its mapped processes and trigger on JobNimbus questions for that business.
2. Test the playbooks: run each playbook's read-only tool call once. If a field name, option or workflow does not resolve, the error names the valid options: fix the profile.
3. **Show the full draft in the chat** and ask: "What is wrong or missing? Did I call anything the wrong thing?" Apply corrections, show only the changed parts, and repeat until they approve. Do not save before approval.
4. Keep the profile under about 250 lines. If the field glossary is long, move it to `references/field-glossary.md` inside the profile folder and link it from the profile.

## Step 8: Save as a personal skill

Target: `~/.claude/skills/jobnimbus-profile/SKILL.md` (Windows: `%USERPROFILE%\.claude\skills\jobnimbus-profile\SKILL.md`), frontmatter `name: jobnimbus-profile`.

**If a profile already exists, update it, never overwrite blindly.** Read it, use it as the base, change only what this interview changed, and tell the user what you changed, added and kept ("Changed: Permitting stuck threshold 7 to 10 days. Added: 3 fields. Kept: all rules"). After approval, copy the old file to `~/.claude/jobnimbus-profile.backup.md` (outside the skill folder), then write the new one.

**With file tools (Claude Code, Cowork):** create the folder and write the file. A new skills folder may need a new session to be picked up.

**Claude Desktop** loads skills from an uploaded zip. With a shell, build it (macOS/Linux):
```
cd ~/.claude/skills && zip -r ~/Desktop/jobnimbus-profile.zip jobnimbus-profile
```
Windows PowerShell:
```
Compress-Archive -Force -Path "$HOME\.claude\skills\jobnimbus-profile" -DestinationPath "$HOME\Desktop\jobnimbus-profile.zip"
```
Then tell them to open Claude Desktop, go to Settings > Capabilities > Skills, upload `jobnimbus-profile.zip` (remove the old upload first when updating), and switch it on.

**Without file tools:** output the complete SKILL.md inside ONE paste-ready command, replacing the placeholder with the approved text. macOS/Linux:
```
mkdir -p ~/.claude/skills/jobnimbus-profile
cat > ~/.claude/skills/jobnimbus-profile/SKILL.md <<'EOF'
<full approved SKILL.md here>
EOF
cd ~/.claude/skills && zip -r ~/Desktop/jobnimbus-profile.zip jobnimbus-profile
```
Windows PowerShell:
```
New-Item -ItemType Directory -Force "$HOME\.claude\skills\jobnimbus-profile" | Out-Null
[System.IO.File]::WriteAllText("$HOME\.claude\skills\jobnimbus-profile\SKILL.md", @'
<full approved SKILL.md here>
'@)
Compress-Archive -Force -Path "$HOME\.claude\skills\jobnimbus-profile" -DestinationPath "$HOME\Desktop\jobnimbus-profile.zip"
```
Then the same upload steps in Settings > Capabilities > Skills.

## Wrap up

Remind them once: the profile contains business details, lives only on their machine (plus their own Claude account if they upload the zip), should not be shared or committed, and never contains the API key. Suggest a first test question taken from a playbook, such as "Which Permitting jobs are stuck?". Say to rerun this skill when stages, fields or rules change; it will update the existing profile.
