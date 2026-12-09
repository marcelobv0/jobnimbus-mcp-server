"""Fake JobNimbus responses shaped like the examples in the JobNimbus Public API documentation.

All names, addresses, and IDs are invented.
"""

from __future__ import annotations

from typing import Any

ACTOR_EMAIL = "alex@example.com"
ACTOR_ID = "usr0000000000000001"
TEAMMATE_ID = "usr0000000000000002"

JOB_ID = "job0000000000000001"
JOB_ID_2 = "job0000000000000002"
CONTACT_ID = "con0000000000000001"

# 2026-11-20 15:00 UTC and 2026-12-01 15:00 UTC.
TS_NOV_20 = 1_795_186_800
TS_DEC_01 = 1_796_137_200


ROOF_TYPES = ["Shingle", "Metal", "Tile", "Flat"]


def _custom_field(
    title: str,
    field: str,
    *,
    type: str = "string",
    options: list[str] | None = None,
    is_ddn: bool = False,
    is_required: bool = False,
    is_currency: bool = False,
    visible: bool = True,
) -> dict[str, Any]:
    """A custom field definition shaped like the ones in `GET account/settings`."""
    return {
        "field": field,
        "title": title,
        "type": type,
        "visible": visible,
        "is_currency": is_currency,
        "options": list(options or []),
        "is_ddn": is_ddn,
        "is_required": is_required,
        "is_searchable": True,
    }


def account_settings() -> dict[str, Any]:
    return {
        "workflows": [
            {
                "id": 10,
                "order": 1,
                "object_type": "job",
                "name": "Roofing",
                "is_active": True,
                "status": [
                    {
                        "id": 101,
                        "name": "Estimate Sent",
                        "order": 1,
                        "is_active": True,
                        "is_closed": False,
                        "is_archived": False,
                        "is_lead": False,
                    },
                    {
                        "id": 102,
                        "name": "Permit Review",
                        "order": 2,
                        "is_active": True,
                        "is_closed": False,
                        "is_archived": False,
                        "is_lead": False,
                    },
                    {
                        "id": 103,
                        "name": "Job Complete",
                        "order": 3,
                        "is_active": True,
                        "is_closed": True,
                        "is_archived": False,
                        "is_lead": False,
                    },
                ],
            },
            {
                "id": 11,
                "order": 2,
                "object_type": "job",
                "name": "Retail",
                "is_active": True,
                "status": [
                    {
                        "id": 201,
                        "name": "Lead",
                        "order": 1,
                        "is_active": True,
                        "is_closed": False,
                        "is_archived": False,
                        "is_lead": True,
                    },
                ],
            },
            {
                "id": 12,
                "order": 3,
                "object_type": "contact",
                "name": "Customer",
                "is_active": True,
                "status": [
                    {
                        "id": 301,
                        "name": "Active",
                        "order": 1,
                        "is_active": True,
                        "is_closed": False,
                        "is_archived": False,
                        "is_lead": False,
                    },
                ],
            },
        ],
        "fileTypes": [
            {"FileTypeId": 1, "TypeName": "Document", "IsActive": True},
            {"FileTypeId": 2, "TypeName": "Photo", "IsActive": True},
            {"FileTypeId": 3, "TypeName": "Old Scans", "IsActive": False},
        ],
        "taskTypes": [
            {"TaskTypeId": 5, "TypeName": "Follow Up", "DefaultName": "Follow up", "IsActive": True},
            {"TaskTypeId": 6, "TypeName": "Old Type", "DefaultName": "Old", "IsActive": False},
        ],
        "activityTypes": [
            {"ActivityTypeId": 7, "TypeName": "Note", "ShowInJobShare": False, "IsActive": True},
            {"ActivityTypeId": 8, "TypeName": "Site Update", "ShowInJobShare": False, "IsActive": True},
        ],
        "sources": [{"JobSourceId": 1, "SourceName": "Referral", "IsActive": True}],
        "custom_fields_job": [
            _custom_field("Roof Type", "cf_string_1", options=ROOF_TYPES, is_ddn=True),
            _custom_field("Permit Number", "cf_string_2"),
            _custom_field("Square Feet", "cf_long_1", type="long"),
            _custom_field("Contract Value", "cf_double_1", type="double", is_currency=True),
            _custom_field("Inspection Date", "cf_date_1", type="date"),
            _custom_field("Warranty Active", "cf_boolean_1", type="boolean"),
            _custom_field("Internal Code", "cf_string_3", is_required=True, visible=False),
        ],
        "custom_fields_contact": [
            _custom_field("Preferred Contact", "cf_string_10", options=["Phone", "Email", "Text"], is_ddn=True),
        ],
        "custom_fields_workorder": [],
    }


def account_users() -> dict[str, Any]:
    return {
        "users": [
            {
                "id": ACTOR_ID,
                "first_name": "Alex",
                "last_name": "Rivera",
                "email": ACTOR_EMAIL,
                "is_active": True,
            },
            {
                "id": TEAMMATE_ID,
                "first_name": "Dana",
                "last_name": "Reyes",
                "email": "dana@example.com",
                "is_active": True,
            },
        ],
        "date_updated": TS_DEC_01,
    }


def job(jnid: str = JOB_ID, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "jnid": jnid,
        "recid": 1234,
        "number": "1234",
        "name": "Smith Residence",
        "type": "job",
        "record_type": 10,
        "record_type_name": "Roofing",
        "status": 101,
        "status_name": "Estimate Sent",
        "date_status_change": TS_NOV_20,
        "date_created": TS_NOV_20,
        "date_updated": TS_DEC_01,
        "created_by": ACTOR_ID,
        "created_by_name": "Alex Rivera",
        "owners": [{"id": ACTOR_ID}],
        "sales_rep": TEAMMATE_ID,
        "sales_rep_name": "Dana Reyes",
        "address_line1": "123 Palm Ave",
        "address_line2": "",
        "city": "Tampa",
        "state_text": "FL",
        "zip": "33602",
        "primary": {"id": CONTACT_ID, "name": "Jane Smith", "number": "88", "type": "contact"},
        "related": [{"id": CONTACT_ID, "name": "Jane Smith", "number": "88", "type": "contact"}],
        # JobNimbus returns each custom field under its system key and under its display name.
        "cf_string_1": "Shingle",
        "Roof Type": "Shingle",
        "cf_string_2": "P-2026-0042",
        "Permit Number": "P-2026-0042",
        "cf_long_1": 2400,
        "Square Feet": 2400,
        "cf_double_1": 18500.5,
        "Contract Value": 18500.5,
        "cf_date_1": 0,
        "Inspection Date": 0,
        "cf_boolean_1": False,
        "Warranty Active": False,
        "description": None,
        "is_active": True,
    }
    record.update(overrides)
    return record


def contact(jnid: str = CONTACT_ID, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "jnid": jnid,
        "number": "88",
        "display_name": "Jane Smith",
        "first_name": "Jane",
        "last_name": "Smith",
        "company": "",
        "email": "jane.smith@example.net",
        "mobile_phone": "(813) 555-0142",
        "home_phone": "",
        "work_phone": None,
        "address_line1": "123 Palm Ave",
        "city": "Tampa",
        "state_text": "FL",
        "zip": "33602",
        "record_type_name": "Customer",
        "status_name": "Active",
        "sales_rep_name": "Dana Reyes",
        "owners": [{"id": ACTOR_ID}],
        "date_created": TS_NOV_20,
        "date_updated": TS_DEC_01,
    }
    record.update(overrides)
    return record


def task(jnid: str = "tsk0000000000000001", **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "jnid": jnid,
        "title": "Call Acme about permit review",
        "description": "",
        "record_type_name": "Follow Up",
        "record_type": 5,
        "date_start": TS_DEC_01,
        "date_end": TS_DEC_01,
        "is_completed": False,
        "priority": 0,
        "owners": [{"id": ACTOR_ID}],
        "related": [{"id": JOB_ID, "name": "Smith Residence", "number": "1234", "type": "job"}],
        "created_by_name": "Alex Rivera",
        "date_created": TS_NOV_20,
        "date_updated": TS_DEC_01,
    }
    record.update(overrides)
    return record


def activity(jnid: str = "act0000000000000001", **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "jnid": jnid,
        "type": "activity",
        "note": "Acme portal shows Permit Review.",
        "record_type_name": "Note",
        "is_status_change": False,
        "primary": {"id": JOB_ID, "name": "Smith Residence", "number": "1234", "type": "job"},
        "related": [{"id": JOB_ID, "name": "Smith Residence", "number": "1234", "type": "job"}],
        "created_by": ACTOR_ID,
        "created_by_name": "Alex Rivera",
        "date_created": TS_DEC_01,
        "date_updated": TS_DEC_01,
    }
    record.update(overrides)
    return record


def change_activity(
    note: str,
    jnid: str = "act0000000000000101",
    *,
    record_type_name: str = "Job Modified",
    at: int = TS_DEC_01,
    old_status: int | None = None,
    new_status: int | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """An activity JobNimbus writes when a job changes: created by "System", with the change in the note."""
    primary: dict[str, Any] = {"id": JOB_ID, "name": "Smith Residence", "number": "1234", "type": "job"}
    if old_status is not None:
        primary["old_status"] = old_status
    if new_status is not None:
        primary["new_status"] = new_status
    record = activity(
        jnid,
        note=note,
        record_type_name=record_type_name,
        is_status_change=record_type_name != "Job Modified",
        created_by="system",
        created_by_name="System",
        date_created=at,
        date_updated=at,
        primary=primary,
    )
    record.update(overrides)
    return record


def file_record(jnid: str = "fil0000000000000001", **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "jnid": jnid,
        "filename": "Beacon-agreement-signed.pdf",
        "content_type": "application/pdf",
        "size": 182_044,
        "record_type_name": "Document",
        "created_by_name": "Alex Rivera",
        "date_created": TS_DEC_01,
        "is_private": False,
        "related": [{"id": JOB_ID, "type": "job", "name": "Smith Residence"}],
    }
    record.update(overrides)
    return record


def results(*records: dict[str, Any], count: int | None = None, key: str = "results") -> dict[str, Any]:
    return {"count": len(records) if count is None else count, key: list(records)}
