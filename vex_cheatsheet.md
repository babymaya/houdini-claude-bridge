# VEX correctness cheat-sheet (read before writing any wrangle code)

Distilled from the corrected reference in `projects/3d/houdini/vex-sop-chop-reference.md` —
every rule below fixes a mistake an LLM actually made in an earlier draft.

## The two big structural rules

1. **CHOP wrangles are stateless per-sample.** You CANNOT carry a value from one sample to
   the next by writing/re-reading an attribute (`f@env_state` across samples does nothing).
   Cross-sample effects (lag, delay, ADSR, random walk, pitch shift) need one of:
   - a dedicated node (Lag / Delay / Trigger / Count CHOP),
   - a feedback input,
   - a stateless reformulation reading other samples via `chinput(input, channel, sample_index)`.

2. **SOP wrangles that CREATE geometry (`addpoint` / `addprim` / `addvertex`) must set
   Run Over: Detail (only once)** — parameter `class` = `detail` on an Attrib Wrangle.
   Left at Points, the snippet runs once per existing element and duplicates everything.

## Real signatures (these exact ones get hallucinated wrong)

| Correct | Wrong (does not exist / wrong shape) |
|---|---|
| `int pts[] = nearpoints(0, @P, radius);` — returns `int[]` | treating return as single int |
| `vector bmin, bmax; getbbox(0, bmin, bmax);` — fills by reference | `getbounds(0, arr)` |
| `vector c = getbbox_center(0);` | a made-up `centroid()` |
| `float v = chop("/ch/chopnet/chan");` — sample a CHOP channel from any context | |
| `chinput(input, @C, @I)` — CHOP: read a sample from an input | |
| `frac(x)` — exists (verified compiles in H21.0.671; `x - floor(x)` equivalent) | the source reference doc wrongly claims VEX has no `frac()` |
| `strlen(s)` | `len(s)` |
| `rand(seed)` — ALWAYS seeded, e.g. `rand(@ptnum)`, `rand(@ptnum + 0.618)` | bare `rand()` / relying on `srand()` |
| `isnan(x)` exists; no `isinfinite()` — detect blow-ups via `length(@P) > 1e9` | |
| quaternion rotate: `vector4 q = quaternion(radians(a), axis); v = qrotate(q, v);` | using `rotate()` on a bare vector |

## Types

- Declare the type you mean: `vector wind = sin(@Time) * 0.5;` is WRONG if wind is a
  scalar — vector-vs-float mismatches are a recurring bug class. Use `float` for scalars.
- Vector literal: `{0, 1, 0}` only for constants; use `set(x, y, z)` with variables.

## Context globals

- **SOP:** `@P @N @Cd @ptnum @numpt @primnum @Time @Frame` (attribute binds: `f@name`, `v@name`, `i@name`)
- **CHOP:** `@C` (channel index) `@I` (sample index) `@Time @TimeInc`; value in/out via `V`
  (e.g. `V = chinput(0, @C, @I) * 2;`)

## Everyday functions (safe list)

`sin cos length normalize distance fit lerp smoothstep clamp noise` — `fit(x, omin, omax, nmin, nmax)`
remaps; `noise(@P * scale)` is Perlin-style; `printf("%d %g\n", @ptnum, @P)` for debugging;
visualize values via `@Cd = set(r, g, b);`.

## HOM conventions (node-building side)

- Build geometry inside a `geo` container at `/obj`; set display AND render flags on the
  final SOP (`node.setDisplayFlag(True); node.setRenderFlag(True)`).
- Wrangle snippet goes in parm `snippet`; run-over class in parm `class`
  (`detail`, `primitive`, `point`, `vertex`).
- After building, verify: cook the node and check `node.errors()` — a wrangle with a VEX
  syntax error fails silently until cooked (use the `get_node_errors` tool).
