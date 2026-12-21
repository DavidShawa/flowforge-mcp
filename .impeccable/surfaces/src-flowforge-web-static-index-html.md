---
version: 1
slug: "src-flowforge-web-static-index-html"
primary_target: "src/flowforge/web/static/index.html"
related_targets: []
---

## Scope

Operate mode. The live view of the workflow system: one page, read-only, served on this machine beside the MCP client.

Audience: the developer running the demo, and clients watching it. Job: see what the agent just did, where each request stands, who holds it, who sent it back and why, and what was refused. Constraints: often half a desktop screen wide; also recorded.

## Direction contract

THESIS: the page follows the request, not the chart. One process diagram owns the screen and the latest call plays out on it. It refuses the dashboard of stat tiles.

OWN-WORLD: multi-part carbonless forms. Carbon-blue rail, white sheet, blue printing ink, and one ply colour per department: blue, pink, canary, green. Colour always means who holds the request. Red is only for refusals. Helvetica, tabular numerals, ruled fields.

STORY: the viewer sees a process appear, a request leave the start, change colour as it changes hands, and stop where a person must act.

FIRST VIEWPORT: 1440 x 900. Rail 232px with processes and requests. Title line with status and the Follow live switch. The diagram across the full remaining width, about 340px high. Below it approvals on the left, activity on the right.

FORM: multi-part form, candidate 3 of 7. seed:69e5e0d58ddf6842. Signature: a slip carrying the request number travels the flows that the server recorded, separates into copies at a fork, and becomes one again at the join. Raises: the changed item stays lit until it is looked at (gate board); the route lies over the diagram and never edits it (orienteering map); a colour code is decoded once, in a legend (catalog sleeve); one item owns the view (video feed).

FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance

## Unresolved

The direction was assigned without asking the user, who had asked for no further questions. It can be re-rolled.
