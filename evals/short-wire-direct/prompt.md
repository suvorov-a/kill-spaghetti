---
tags: [skill-creator]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

Скопировал через Ctrl+C ноды из BP_Example — ивент RunTwice и три вызова Print String подряд, у последних двух слева стоит Self, подключённый к WorldContextObject через reroute-ноды. Ещё есть провод от последнего Print String назад к первому (петля). T3D в файле short_wire.t3d. Приведи в порядок и положи готовый T3D в tidy.t3d — я сам вставлю его в граф через Ctrl+V. Редактор не трогай.

Input files: short_wire.t3d
