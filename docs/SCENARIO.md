# 修表工坊预检报价曝光与收件确认的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`rank-watch-intake-offers` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-watch-intake-offers` | `edition`、`accepted` |
| 2 | `publish-intake-offers` | `edition`、`epoch` |
| 3 | `bind-receiving-register` | `generation` |
| 4 | `import-estimate-cohorts` | `recorded` |
| 5 | `bind-receiving-register` | `generation` |
| 6 | `import-estimate-cohorts` | `recorded` |
| 7 | `rank-watch-intake-offers` | `selected`、`epoch` |
| 8 | `record-watch-arrival` | `recorded`、`item` |
| 9 | `import-estimate-cohorts` | `recorded` |
| 10 | `diagnose-current-inputs` | `violations`、`findings` |
| 11 | `rank-watch-intake-offers` | `selected` |
| 12 | `compare-receipt-inputs` | `repeatable_inputs` |
| 13 | `import-estimate-cohorts` | `recorded` |
| 14 | `diagnose-current-inputs` | `violations`、`findings` |
| 15 | `rank-watch-intake-offers` | `selected` |
| 16 | `import-estimate-cohorts` | HTTP 409 |
| 17 | `sample-outcomes` | 业务成功 |
