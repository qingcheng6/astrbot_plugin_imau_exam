# AstrBot IMAU ExamSync 扫码版

个人教务考试插件 v0.2.4。它通过学校统一身份认证页面引导用户扫码，查询考试安排、比较变化并生成通知。认证备份与普通数据备份使用独立格式。旧只读桥接见 [独立服务](https://github.com/qingcheng6/imau-examsync)。

请将源码解包至隔离 AstrBot 实例的 data/plugins/astrbot_plugin_imau_exam_qr，保留这个插件标识。按照元数据声明使用 AstrBot 4.29.4 或后续兼容版本。安装依赖并重载后，在独立实例使用本人授权的账号扫码，检查收件配置后再开启通知。备份导入和回滚应确认版本及访问权限。

离线测试覆盖备份、迁移与通知排版。将本目录命名为 astrbot_plugin_imau_exam_qr 后，把其父目录加入 PYTHONPATH 运行 python -m pytest tests。真实扫码、校网和投递需现场验收。

## 开发与授权

使用 AI Agent 辅助开发、迭代与验证。此发布用于公开展示，未附加开源再分发许可。原有署名与依赖的许可证分别适用。

## 2026-12-07 离线验证

16 项离线测试通过。
