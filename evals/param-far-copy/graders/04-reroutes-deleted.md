---
type: llm
focus: trace
weight: 2
---

The two old reroute nodes on the way from the function entry to Control Booster.Active are deleted (plan.json unknots lists the wire entry.bEnabled -> Control Booster.Active with both knot ids) and the plan creates no new reroute node for the bEnabled wires (knots is empty): the argument reaches its calls through the getters, not through reroutes
