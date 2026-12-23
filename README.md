# 世界书 · WorldBook

> AstrBot 插件 · `astrbot_plugin_worldbook`  
> 作者：夕小柠  
> 版本：v1.2.0

根据聊天内容，把设定按关键词或常驻规则注入给模型。带 WUI 管理面板，支持 SillyTavern 世界书导入。

仓库地址：https://github.com/hex530/astrbot_plugin_worldbook

## 功能

- 关键词条目：扫描当前消息和最近上下文，命中关键词时注入
- 常驻条目：每次请求都会注入
- 匹配模式：any / all / 正则
- 进阶：优先级排序、Token 预算、冷却、概率触发、递归触发、注入位置自选
- 生效范围：所有对话 / 仅指定会话 / 仅指定用户；装了 bridge 插件时，指定用户还能识别统一人物 ID
- 上下文查看：查看每次实际喂给模型的请求、命中和 token 估算，可翻阅、可清空
- WUI 面板：条目增删改查、启用开关、测试匹配、导入导出、上下文查看
- 导入：支持 SillyTavern 世界书格式

## 安装

把本仓库放到 AstrBot 的 `data/plugins/astrbot_plugin_worldbook/` 目录，然后在面板里重载插件（或重启 AstrBot）。

也可以使用你所用的 AstrBot 版本的插件安装入口，填入本仓库地址：

https://github.com/hex530/astrbot_plugin_worldbook

不需要额外安装 Python 依赖。

## 使用

面板入口：AstrBot 面板 → 插件 → 世界书。

在面板里新建条目：

- 关键词条目：填写关键词，聊天命中时注入
- 常驻条目：打开“常驻”，每次请求都会注入
- 可以设置优先级、Token 预算、冷却、概率、递归、注入位置和生效范围
- 面板里的“测试匹配”可以测试会话/用户范围；示例 ID `123456789` 和 `aiocqhttp:FriendMessage:123456789` 只是占位，换成自己的即可
- 配置页有总开关 `enabled` 和调试日志 `debug_log`

## 数据存放

插件运行时数据保存在 AstrBot 的插件数据目录，不随本仓库发布：

```text
data/plugin_data/astrbot_plugin_worldbook/worldbook.json   # 世界书条目和设置
data/plugin_data/astrbot_plugin_worldbook/captures.json    # 上下文捕获记录
```

仓库里只有插件代码和默认配置。

## 作者

夕小柠 · https://github.com/hex530
