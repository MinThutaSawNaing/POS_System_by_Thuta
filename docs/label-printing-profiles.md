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
`default_profile_id`. Managers save that document with `PUT /api/settings`,
including the existing active-branch identity guard. Both label print routes
accept optional `profile_id`; omitting it uses the enabled branch default.
Unknown, disabled, and foreign-branch IDs are rejected instead of silently
printing another layout. Legacy `label_geometry` saves update only the default
profile once profiles have been saved.

Profiles validate dimensions, integer column counts, finite values, unique IDs
and names, offsets, and an enabled default. There is a limit of 50 profiles per
branch. Printer references and names are rendered as text, not trusted HTML.