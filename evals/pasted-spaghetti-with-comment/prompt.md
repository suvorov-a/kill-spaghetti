---
tags: [skill-creator]
max_turns: 20
timeout_seconds: 600
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

Скопировал через Ctrl+C ноды из BP_Example — ивент ToggleLamp, который вызывает SetVisibility у LampMesh. Там макаронина: геттер стоит левее ивента, SetVisibility вообще слева от ToggleLamp, провода крест-накрест. T3D в файле spaghetti_lamp.t3d. Причеши цепочку и накрой её комментарием «Включить лампу». Готовый T3D положи в tidy.t3d — я сам вставлю его в граф через Ctrl+V. Редактор не трогай.

Input files: spaghetti_lamp.t3d
