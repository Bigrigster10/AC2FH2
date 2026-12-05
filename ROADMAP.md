# AC2FH2 roadmap

Owner's goals for the converter (kept up to date by Claude; tell Claude to change it).
Done items are listed at the bottom.

## Short term: make one car work properly (the Subaru)
1. **Engine sounds**: the car's own FH2 sound file from the AC recordings. v0.26-v0.28 were silent because our
   builder damaged the file (two bugs, found and fixed; the converter now checks every bank before writing it).
   v0.29 is the first correct one. v0.30 remixes it so low rpm carries the AC engine mic too (v0.29 idled on a dull
   exhaust-only rumble) at full 44.1 kHz quality: owner says it sounds "actually perfect". v0.31: turbo blow-off
   (the car had a supercharger as its stock part, so the game never played turbo sounds); backfires only happen
   with exhaust/cam upgrades in FH2 (game rule, stock cars too). Waiting for the in-game check.
2. **Body shading**: paint should look like FH2 paint, not flat or plasticky (smooth normals, baked AO).
3. **Fuel needle** (and other small gauges) moving.

## Mid term: make cars feel like real FH2 cars, then build the app
1. **Correct parts**: proper upgrade options (rims, tyres, engine parts); paint and vinyls apply properly.
2. **Better donor matching**: scan every car in the FH2 install (body shape, driver side, sound), not just 5.
3. **Test 3 to 5 different AC cars** (old car, supercar, FWD hatchback, AWD car) to catch what the Subaru doesn't show.
   Includes making the light mapping work for any donor (light presets differ per car).
4. **Automatic speedo calibration**: detect when an AC mod's needle settings don't match its own dial (no hand tuning).
5. **The desktop app** (`.exe`):
   - Pick the AC car folder(s) and the FH2 folder.
   - Preview stats, class and price, and edit them.
   - Review how each surface is converted (paint, glass, chrome...).
   - Optional previews: car picture, wheels, dashboard needles.
   - One click to convert; the mod goes straight into the Extra Options mods folder.
   - **Bulk mode with "skip all menus"**: every choice has an automatic default, auto car ids, one mod per car,
     a warnings summary at the end.
   - **About page + donation link** (Ko-fi / PayPal; link also in the GitHub README). The tool stays free:
     no paid features, never sell converted cars (other modders' work, car brand trademarks, game terms).
     About page credits AC car authors and says to respect each car's licence.

## Long term: polish and extras
1. **Lower-detail models (LODs)** so many converted cars on screen run smoothly.
2. **Damage and dirt** on converted cars.
3. **Update and remove** converted cars safely without breaking saves (ids stay stable; warn to sell first).
4. **Share-ready mods** other people can install.
5. **More AC cars**, including ones built for CSP (Custom Shaders Patch) where possible. Never encrypted cars.

## At release (owner's to-do)
- Follow up with the people who asked about the converter while it was being made (e.g. the Reddit thread
  about which physics it uses): post the release link there.
- Add the donation link (Ko-fi / PayPal) to the app's About page and the GitHub README.

## Done
- Car loads, drives, buyable, right driver side, paints and special paints, upgrades menu works (v0.1–v0.6).
- Wheels: stock-style morphing rims, correct size/stance, visible at speed, brakes behind spokes (v0.17).
- Wiper / cowl area no longer see-through (v0.18).
- Working lights: headlight beams, tail, brake, both reverse lamps (v0.21).
- New Autoshow pictures (proper renderer, no longer mirrored) and moving speedo/tacho needles + dial glow (v0.22).
- Side mirrors work (FH2 real-time mirrors) and the engine makes its full AC power (586 hp) with the right
  engine name/displacement (v0.23-v0.24). Stats guess: ~+-23 PI typical; traction-limited cars get a warning.
- Thumbnail colours, Autoshow stats can be set from the in-game values (v0.15–v0.16).
