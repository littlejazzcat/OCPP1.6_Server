# 项目工作约定

本文件是给所有会话的常驻规则。改完任何东西，按"完成标准"收尾，不要停下来问要不要做。

## 完成标准（每次改动都走完）

1. **涉及用例生成规范时同步 skill**
   改动落在 `.claude/skills/ocpp-test-case/`（`SKILL.md` / `scripts/build_cases_xlsx.py` / `references/`），
   或改了用例字段、校验、模板说明页时，必须：
   - 更新 `SKILL.md`（字段表、规则、检查清单）
   - 重新生成 `资料/测试模式开发/测试用例模板.xlsx` 与 `资料/测试模式开发/测试用例_示例.xlsx`
   - 示例直接跑它自己的 `references/spec-example.json`；模板从现有内容反推 spec
     （`auto_require` / `auto_manual` 关掉，`auto_cleanup` 开着），保证除新增项外内容不变
   - 跑 `tests/test_case_generator.py`、`tests/test_step_schema.py`、`tests/test_mcp_e2e.py`

2. **涉及测试端 / 服务端行为、接口、字段时同步文档**
   - `readme/架构文档.md`：数据模型、执行链、接口
   - `readme/测试端介绍.md`：页面能力、用例格式、模板构成
   - `readme/MCP接入说明.md`：工具与返回字段
   - `README.md`：对外能力与使用入口

3. **跑受影响测试，全绿再打包**
   见 `readme/服务端开发与修改流程.md` 第六节；执行/判定类改动至少跑
   `test_executor` + `tests/js/runner.test.js` + `test_mcp_e2e`。

4. **打包两种模式**
   ```bat
   build.bat onefile
   build.bat onedir
   ```
   产物：`dist\onefile\ocpp_server.exe`、`dist\onedir\ocpp_server\ocpp_server.exe`。
   打包前确认没有运行中的 `ocpp_server.exe`（脚本按文件锁检查产物 exe 与 `data\ocpp_server.db`，被占用立即中止）。
   `dist\onedir\ocpp_server\data` 与 `dist\onefile\data` 由脚本自动备份/恢复，不要手工删。

5. **写改动记录与问题记录**
   - `update/<YYYYMMDD>.md`：本次改了什么、改了哪些文件、怎么验证的。
     同一天改了多次就**增量追加到同一份**，不要新建第二份。
   - `issue/<YYYYMMDD>.md`：本次发现的问题（现象 / 根因 / 影响 / 处置）。
     按**发现日期**归档；修好了也保留，标明已修。
   - `需求/`：只读。记录待做或要改的功能与逻辑，由人维护，**不要主动修改其中内容**。

## 语义来源

- 用例语义唯一来源：`services/step_schema.py`（导入端与 skill 生成器共用）
- 执行推进只由 `advance_on` 决定；浏览器 `static/js/test_mode/runner.js` 只执行，不判定
- 判定唯一权威：服务端 `services/test_verdict.py`

## 不要做

- 不手写 xlsx，用 skill 生成
- 不把某台设备的行为写成通用标准；设备差异走 `profile` + `deviations`
- 不在页面端新增判定逻辑
- 不动 `需求/` 里的内容（只读）
