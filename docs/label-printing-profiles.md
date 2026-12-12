# Label printing profiles

Use **Settings → Label Printing** to save one profile for each printer/label-roll
setup. A printer can have multiple profiles if its roll is changed regularly.
Profiles belong to the active branch, not the entire installation.

## Setup

1. Select the existing default profile, or add/duplicate a profile.
2. Give it a recognizable name and optionally a printer reference.
3. Set the physical label width, height, columns across the roll, horizontal
   gap and vertical gap. Measurements are millimetres.
4. If needed, use positive X/Y offsets to move content right/down inside each
   label. Offsets do not change the roll width or feed pitch.
5. Choose an enabled default profile and save. Disabled profiles remain stored
   but cannot be selected for a new print job.

Adding, duplicating, changing the default, and disabling are staged until the
Label Printing save button is pressed. Manager access is required for saves.

## Printing

In **Products → Generate Barcode Labels**, select the appropriate profile,
products, and quantities. The profile is fixed for that generated document;
printing with another profile does not change the saved default.

Select the actual physical printer in the browser print dialog. The saved
printer reference is a reminder, not automatic or silent printer routing.
Print at **100% / Actual size**, no margins, headers or footers. Match the
printer driver's paper/stock configuration to the profile and calibrate the
printer's media sensor as required by its hardware.

Both HTML and PDF output use one printed page per row of roll labels, including
the vertical gap in the feed pitch. These profiles are for continuous label
rolls, not fixed-sheet/A4 layouts. Test a small run on every physical printer
before printing large quantities, and scan the resulting barcodes.

## Existing installations and compatibility

No database schema migration or additional dependency is needed. Until profiles
are saved, the current branch's existing label dimensions appear as a virtual
**Default label profile**. The first profile save persists the profile document
in the existing branch settings storage without deleting legacy values.

`GET /api/settings` includes `label_profiles`, containing `profiles` and
`default_profile_id`, plus a top-level opaque `label_profiles_revision` string.
Managers save that document with `PUT /api/settings`, including the existing
active-branch identity guard and the revision received when their edits began:

```json
{"branch_id": 1, "label_profiles_revision": "<opaque revision from GET>", "label_profiles": {"profiles": [], "default_profile_id": "..."}}
```

The example only illustrates the envelope; send the complete valid profile list.
Successful PUT responses include the new revision. A missing or stale revision
returns HTTP **409** with `code: "label_profiles_conflict"` and a reload message.
No part of that request is saved, including unrelated settings in the same body.
Reload settings, review the other device's changes, and explicitly reapply edits;
do not automatically retry an old document using a new revision. Existing profile
rows use a conditional database update of the exact stored value. First creation
uses the unique settings key to arbitrate concurrent inserts. Both are in the
same transaction as other settings. Even the virtual legacy default has a
revision, so changes before the first profile save invalidate an older draft.

Both label print routes
accept optional `profile_id`; omitting it uses the enabled branch default.
Unknown, disabled, and foreign-branch IDs are rejected instead of silently
printing another layout. Optional `label_profiles_revision` on either print route
rejects a changed saved layout with the same 409 response; legacy callers may omit
it. An already generated document remains a snapshot.

Legacy `label_geometry` saves retain their pre-profile behavior, but once profiles
exist they return 409 asking the client to reload and use profiles. This prevents
older devices from bypassing concurrency protection.

Devices share profiles only when connected to the **same server/database and
same branch**. Independent installations do not synchronize. Refresh/reload
settings (or refresh the profile picker) to fetch another device's saved changes;
there is no instant push synchronization. Unsaved local edits should not be
silently replaced during refresh.

Profiles validate dimensions, integer column counts, finite values, unique IDs
and names, offsets, and an enabled default. There is a limit of 50 profiles per
branch. Printer references and names are rendered as text, not trusted HTML.
Both HTML and PDF jobs accept at most 100 submitted product IDs and 5,000 total
label instances. Duplicate IDs are printed once in first-selection order (but
still count toward the 100 submitted-ID bound). Quantities retain the existing
1–500 per-product clamp, and the total bound is checked after that clamp and
deduplication, before querying products or rendering barcodes. Excessive runs
return 400; split them into smaller print jobs.