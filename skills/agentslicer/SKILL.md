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
  (`start_print`, `clear_error` with resume, raw moves), without the user's
  explicit OK **in this conversation** for this specific job.
- Before `start_print`: call `camera_frame` and look. The bed must be empty and
  the right plate installed. Tell the user what you saw.
- Say which printer, file, plate, filament and AMS slots you will use, plus the
  estimated time and weight, and wait for "yes".
- `stop_print` is always allowed when the user asks or something is clearly
  wrong (spaghetti, detached part, crash); say what you saw.

## Slicing workflow

1. `list_profiles` for machine / process / filament names (filter with
   `contains`, e.g. "@BBL P2S"). Default: P2S 0.4 nozzle, 0.20mm Standard, Bambu
   PLA Basic.
2. Before slicing, read `printer_status` (AMS trays) and pass the loaded spool
   colours as `filament_colors`, so AMS matching picks the right slots.
3. `slice(models=[absolute paths], ..., overrides={...})`. Only use setting keys
   you got from `find_settings`; an unknown key fails the slice.
4. **Show the user the preview.** `slice` returns an iso preview image and its
   path (`preview_image`). Always put it in your reply as a Markdown image with
   that absolute path, e.g. `![preview](/abs/path.png)`, so the user sees what
   will print before deciding. Do the same for any `preview` you discuss.
5. **Supports.** If `slice` returns `needs_support: true` (Orca's own check found
   floating regions, a cantilever or large overhangs with support off), never
   just print it: tell the user, then re-slice with
   `overrides={"enable_support": "1"}` (or re-orient) and show the new preview.
   Also read every `orca_warnings` entry and pass it on.
6. Check the result: `analyze_print` (overhangs, bridges, thin walls, first
   layer) and `preview` (iso, top, or a single layer). Fix problems with
   overrides and slice again rather than printing a known-bad slice.
7. `plan_ams_mapping` to show which spool each filament will use; resolve any
   warning (no matching type, colour far off, spool under 10%) with the user.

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
  maps AMS slots automatically (refuses if a filament has no matching spool).
- `start_monitoring` then poll `monitor_events(since_seq)` at a pace that fits
  the job (e.g. every few minutes, or after the first layer). Events include
  layer changes, step changes, errors and camera frames.
- `check_progress` returns the live camera frame next to a render of what the
  print should look like at the current layer, from the same viewpoint: compare
  them to spot failures.
- Errors come with `error_text`; explain it in plain words and suggest the fix.
