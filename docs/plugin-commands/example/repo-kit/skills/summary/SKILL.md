---
name: summary
description: 总结提交记录和可能影响
user-invocable: true
disable-model-invocation: true
---

按主题归纳用户指定范围内的提交。没有指定范围时，总结当前分支最近五次提交。
每个主题附上对应的提交短标识，区分已确认的变更与推测的影响。只读取记录，保留工作区原样。
