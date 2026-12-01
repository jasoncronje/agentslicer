---
name: agentslicer
description: Slice 3D models with OrcaSlicer, inspect the result, and print on a Bambu Lab printer over LAN using the agentslicer MCP tools. Use when the user wants to slice an STL/3MF/STEP/OBJ, tune print settings, check a print for problems, start, watch or stop a print, or ask what their printer is doing.
---

# AgentSlicer

The `agentslicer` MCP tools sit on top of the user's own OrcaSlicer: profiles,
printers (IP, serial, access code) and filament ids all come from their Orca
install. Nothing to configure here. If a printer tool says no printer is found,
the user must connect it in Orca's Device tab (LAN mode) first.

## Safety rules (never skip)

- Never start a print, or anything that heats or moves the printer
  (`start_print`, `resume_print`), without the user's explicit OK **in this
  conversation** for this specific job.
- Before `start_print`: call `camera_frame` and look. The bed must be empty and
  the right plate installed. Tell the user what you saw.
- Say which printer, file, plate, filament and AMS slots you will use, plus the
  estimated time and weight, and wait for "yes".
- Never pass `accept_ams_warnings=true`, or pass a refused plan back as
  `ams_slots`, on your own: show the user the warnings first and get their OK.
  A wrong-printer or wrong-nozzle refusal has no override: re-slice.
- `pause_print` and `stop_print` are always allowed. Not sure what you see:
  `pause_print`, show the user the camera frame and ask. Sure something is
  wrong (spaghetti, detached part, crash), or the user asks: `stop_print`,
  which cannot be undone. Say what you saw either way.
- `resume_print` only with the user's OK for this paused print
  (`user_confirmed=true`), after they have seen why it was paused.

## Slicing workflow

1. `list_profiles` for machine / process / filament names (filter with
   `contains`, e.g. "@BBL P2S"). Default: P2S 0.4 nozzle, 0.20mm Standard, Bambu
   PLA Basic.
2. Before slicing, read `printer_status` (AMS trays) and pass the loaded spool
   colours as `filament_colors`, so AMS matching picks the right slots.
3. `slice(models=[absolute paths], ..., overrides={...})`. Only use setting keys
   you got from `find_settings`; an unknown key fails the slice. For a project
   `.3mf` (MakerWorld downloads), the maker's own print settings (supports,
   walls, infill, seam...) are kept by default and listed in `kept_from_model`:
   tell the user, and don't drop them unless asked. A `kept_note` without
   `kept_from_model` means the file's base profile is unknown here, so none of
   its settings were applied: tell the user. Every slice writes a new, uniquely
   named file; always use the `file` the slice returned.
   A project `.3mf` also returns `model_wants`: the filaments it was made for
   (slot, type, colour, used or not), its printer, nozzle and bed type. Tell the
   user what it needs and read every `model_warnings` sentence to them. Pass one
   filament profile per used slot, with the same material types, and the
   colours as `filament_colors`. A model that prints in more filaments than you
   gave is refused with the slots and types it needs: ask the user which
   spools to use, then slice again. Don't pass `keep_model_filaments=true`
   unless the user wants the file's own filament settings for those slots.
4. **Show the user the previews.** `slice` returns an iso preview of the
   toolpaths (`preview_image`) and a plate view of the whole bed with each part
   labelled where it sits (`plate_image`). Always put both in your reply as
   Markdown images with their absolute paths, e.g. `![plate](/abs/path.png)`,
   so the user sees what will print before deciding. Do the same for any
   `preview` you discuss.
5. **Plate layout.** Several parts are arranged by Orca by default. If `slice`
   returns `plate_warning` (Orca put some parts on plate 2+), tell the user and,
   when they want one plate, re-slice with `arrange="pack"` (tight packing onto
   one plate; lower `spacing`, default 3 mm, packs tighter) or exact
   `placements`. To lay out a plate yourself, call `plate_layout(models)` for
   the bed size and each part's footprint, then
   `slice(models, placements=[{"x", "y", "rotation"}, ...])`, one entry per
   part in `plate_layout`'s order. `arrange="off"` keeps a 3MF's own layout.
   With `pack` or `placements`, a 3MF's modifiers and support blockers or
   enforcers are not kept (listed in `layout_warnings`: tell the user), and a
   3MF with a negative part is refused: slice it with `arrange="orca"` or
   `"off"` instead.
   Check the plate view before printing.
6. **Supports.** Never tell the user a part "doesn't need support" from
   overhang counts in `analyze_print`; they can't show that. Orca's own check is
   authoritative. If `slice` returns `needs_support: true` (Orca's own check found
   floating regions, a cantilever or large overhangs with support off), never
   just print it: tell the user, then re-slice with
   `overrides={"enable_support": "1"}` (or re-orient) and show the new preview.
   Also read every `orca_warnings` entry and pass it on.
7. Check the result: `analyze_print` (bridge, overhang and support layers,
   first layer footprint, seams) and `preview` (iso, top, plate, or a single layer). Fix problems with
   overrides and slice again rather than printing a known-bad slice.
8. `plan_ams_mapping` to show which spool each filament will use; resolve any
   warning (no matching type, colour far off, spool under 10%) with the user.
   If the user says a slot holds something else than the printer reports (a new
   spool, wrong colour), fix it with `set_ams_filament(slot, filament, color)`
   (slot 0 = AMS 1 slot 1; `external_spool=true` for the external spool), then
   plan again. Only change slots the user told you about.

## The user's own presets

`list_profiles` returns `system` and `custom`: the user's own filament and process
presets from Orca (e.g. their tuned "OVERTURE PLA Basic @Bambu Lab P2S 0.4 nozzle"
or "0.20mm Gridfinity Bins @BBL P2S"). When the user names a brand or a job that a
custom preset matches, use it for `slice`, `find_settings` and `set_ams_filament`
rather than a generic system preset, and say which one you used.

## Finding settings

`find_settings` covers all of Orca's 600+ settings:
- no args: Orca's tabs and pages (process / filament / machine)
- `page` (+ `kind`): every setting on a page
- `search`: names, groups and Orca's descriptions; problem words work
  ("stringing", "warping", "stronger", "supports easier to remove", "seam")
- `keys`: type, unit, range, allowed values, default and the profile's value

Common fixes: stringing -> retraction_length, nozzle_temperature, wipe;
warping -> brim_type/brim_width, bed temperature, raft_layers; weak parts ->
wall_loops, sparse_infill_density; hard-to-remove supports ->
support_top_z_distance, support_interface_spacing.

## Printing and watching

- `start_print(file, user_confirmed=true)` re-uploads the file every time and
  maps AMS slots automatically. It returns `error: "not started, ..."` instead
  of printing when:
  - the file was sliced for another printer model or nozzle size: slice again
    with this printer's machine profile, don't work around it.
  - a filament has no matching spool, or the AMS plan has any warning (colour
    far off, spool under 10%, two filaments on one spool). The result holds the
    plan: show it to the user. If they want it as it is, call again with the
    returned `ams_slots` or `accept_ams_warnings=true`; otherwise fix the spool
    (`set_ams_filament`, load another) and call again.
- Your own `ams_slots` or `external_spool=true` is not checked for warnings, so
  only pass them with a mapping the user has seen.
- If the result has `warnings`, a check could not run (older file without a
  printer id, printer not reporting its nozzle): tell the user which.
- `start_print` starts the background watcher itself. It does not look at the
  print: **you** must. Call `check_progress` after the first layer and then
  every few minutes while you can (use your environment's scheduling or loop
  feature if it has one). Spaghetti, webbing/stringing between parts, a
  detached or shifted part, or a missing section: `stop_print` and tell the
  user what you saw. If it only might be one of those (dark or blurry frame,
  a shadow, something you can't name): `pause_print`, show the user the frame
  and let them decide between `resume_print` and `stop_print`. Both refuse
  with a reason when the printer's state doesn't fit (pause needs RUNNING,
  resume needs PAUSE).
- If you can't keep checking (your turn is ending, no scheduling), say so
  plainly: "No one is watching this print except the printer's own spaghetti
  detector." Never imply you are watching when you aren't.
- `monitor_events(since_seq)` lists state/step/layer changes, errors and
  saved camera frames since you last looked.
- `check_progress` returns the live camera frame next to a render of what the
  print should look like at the current layer, from the same viewpoint: compare
  them to spot failures. Pass the file the print was started from. If the
  printer is running a different job (`file_matches: false`) or hasn't reached
  layer 1, you get the camera frame only: say so, don't judge the print from it.
- Errors come explained: `error_text` for the print error code, and each
  entry of `errors` (the printer's HMS messages) has a `level` and a `text`.
  Explain them in plain words and suggest the fix. A `text` of null means no
  explanation is known: give the user the `code`, don't guess its meaning.
- `clear_error` only dismisses the error message; it does not resume a paused
  print. Use `resume_print` for that.
