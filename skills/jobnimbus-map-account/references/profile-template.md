# Profile template

Fill this in during Step 7 of `jobnimbus-map-account` and save it as `jobnimbus-profile/SKILL.md`. Replace every `<placeholder>`. Delete rows or sections that do not apply or write "Not discussed" rather than guessing. Use real data only from the interview. The invented values below (roofing and solar examples) show the expected level of detail; remove them.

Rules for filling it:
- Field and status names are copied exactly as in the account (`jobnimbus_get_account_schema`).
- No API key, no customer names, addresses or phone numbers.
- Under about 250 lines. If the field glossary is long, move it to `references/field-glossary.md` in the profile folder and link it.

The template (everything between the outer fences):

````markdown
---
name: jobnimbus-profile
description: <Business name>'s guide to its own JobNimbus account, covering <process 1>, <process 2> and <process 3>. Use whenever the user asks about JobNimbus jobs, contacts, tasks, stages, custom fields (<two or three field names>), stuck jobs or notes for <Business name>, or wants Claude to add a note, task or field update there, even if they do not say "profile".
---

# <Business name> JobNimbus profile

Last updated: <YYYY-MM-DD>. If a field, status or workflow named here is not found in the account, call `jobnimbus_get_account_schema`, tell the user this profile may be out of date, and offer to rerun `jobnimbus-map-account`.

## Account overview

- Business: <what they do, e.g. residential roofing and solar installation, 2 crews, 3 office staff>
- Workflows: <workflow names and what each is for>
- Default workflow: <name, or "none">
- Time zone: <IANA name>
- Users of this profile: <roles, e.g. office admin, project manager>
- Server write kinds enabled when mapped: <notes,tasks,... (check `configure --show`)>

## Processes

| Process | Goal | Workflow | Owner role | Typical questions |
|---|---|---|---|---|
| <Permitting> | <Permit approved before install is scheduled> | <Residential Roofing> | <Office admin> | <Which permits are stuck? What is missing for job X?> |
| <Utility interconnection> | <...> | <Solar> | <...> | <...> |

## Workflow and stage map

| Workflow | Stage (exact status) | Order | Process | "Done" means | Stuck after (days) | Notes |
|---|---|---|---|---|---|---|
| <Residential Roofing> | <Permitting> | <4> | <Permitting> | <Permit Status = Approved and Permit Number filled> | <10> | <Revision loops back here> |
| <Residential Roofing> | <Install Scheduled> | <5> | <Scheduling> | <Install Date set and crew confirmed> | <14> | |

Closing statuses: <Won: ..., Lost: ..., Cancelled/archived: ...>.
Finished but not marked closed in JobNimbus: <e.g. Completed>. For stuck-job questions in <Residential Roofing>, pass `statuses=[<the open statuses above>]` to `jobnimbus_list_stale_jobs`, so these finished jobs are left out.
Rework paths: <e.g. Permit Revision returns to Permitting>.

## Field glossary

Names are case-insensitive display names; the cf key also works in tool calls.

| Display name | cf key | Type | Meaning | Allowed values / format | Claude may update? |
|---|---|---|---|---|---|
| <Roof Type> | <cf_string_12> | <dropdown> | <Roof material of the existing roof> | <Asphalt Shingle, Metal, Tile, Flat> | <Ask first> |
| <Permit Number> | <cf_string_15> | <text> | <City permit ID; blank or "TBD" means not issued yet> | <PRM- plus 6 digits> | <Never> |
| <Utility Account #> | <cf_string_21> | <text> | <Customer's utility account; needed for interconnection> | <digits only, no dashes> | <Yes> |
| <System Size (kW)> | <cf_double_3> | <number> | <DC size in kW; 0 means not designed yet> | <e.g. 7.84> | <Never> |
| <Install Date> | <cf_date_2> | <date> | <First day crew is on site> | <ISO date in the account time zone> | <Ask first> |

Standard fields I rely on: <sales rep = who sold the job; owners = project manager; ...>.
Quirks: <a number split across two fields, values that mean "unknown", fields used on one workflow only>.
Fields with data but not used in these processes: <list, or "none">.

## Playbooks

Common question -> tool call. Use display names in `custom_filters` and `fields`. Date values are ISO dates in the account time zone.

- **"Which permits are stuck?"** -> `jobnimbus_list_stale_jobs` with `workflow="<Residential Roofing>"`, `statuses=["<Permitting>"]`, `days=<10>`. Then `jobnimbus_get_job` for each with `fields=["<Permit Number>", "<Permit Status>"]`.
- **"Approved permits with no install date"** -> `jobnimbus_search_jobs` with `custom_filters=[{"field":"<Permit Status>","op":"equals","value":"<Approved>"},{"field":"<Install Date>","op":"is_not_set"}]` and `fields=["<Permit Number>","<Install Date>"]`.
- **"How many solar jobs are waiting on the utility?"** -> `jobnimbus_count_jobs_by_status` with `workflow="<Solar>"` and `custom_filters=[{"field":"<Utility Account #>","op":"is_set"}]`; then `jobnimbus_list_stale_jobs` for `statuses=["<Interconnection Submitted>"]`, `days=<30>`.
- **"When did this job's permit status change?"** -> `jobnimbus_get_job_history` for the job (history is incomplete for values set by import or bulk edit; say so).
- <Add the questions this business asks most.>

## Write rules

- Notes: <style/template, e.g. `[Permitting] what happened, next step, date`>. Add notes only when the user asks or approves the text.
- Tasks: type <Follow Up>, due <2 business days> unless told otherwise, assigned to <role>. Check `jobnimbus_list_tasks` first to avoid duplicates.
- Fields: only the fields marked Yes or Ask first above; show old and new value and get approval before an "Ask first" change.
- Status changes: <never / only after the user confirms>. JobNimbus resets stage dates and the status-change date and the API cannot undo it.
- Never: <e.g. contact customers, edit Permit Number, touch jobs owned by X>.
- If a write is refused, the write kind is not enabled: tell the user to run `uvx jobnimbus-mcp-server configure --writes <list>` and restart.

## What else to know

The owner's own words, grouped by heading. Keep detail; do not summarize.

### Business rules
- <e.g. No install is scheduled before the permit is approved.>

### Abbreviations and jargon
- <e.g. AHJ = the city or county office that issues permits.>

### Special handling (customers, vendors, lenders, utilities, cities)
- <e.g. Orders for <vendor> must be placed before noon.>

### Never do
- <...>

### How success is measured
- <e.g. Days from permit approval to install; number of jobs stuck over 10 days.>

### Other
- <seasonality, known data problems, anything that confuses new hires>
````
