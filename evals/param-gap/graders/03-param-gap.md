---
type: llm
focus: trace
weight: 3
---

Every parameter keeps its distance from the call it feeds: in tidy.t3d each of the three Self nodes and the StatusText getter has its right edge (NodePosX + 128 for a Self pill, NodePosX + about 128 for the StatusText pill) at least 32 px left of NodePosX of its Print String - none touches or overlaps the pin it feeds, and none is more than 80 px further than that
