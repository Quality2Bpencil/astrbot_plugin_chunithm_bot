# Ku2uka Bot 使用指南

## 账号绑定

目前只支持落雪 (https://maimai.lxns.net)。

一些功能无需手动绑定账号，只需要在 落雪官网 $\rightarrow$ 账号详情 $\rightarrow$ 第三方应用 $\rightarrow$ 第三方账号绑定 中绑定 $\text{QQ}$ 号即可。

一些功能需要手动绑定账号。与 $\text{bot}$ **私聊** 发送“$\text{/bind}$”即可。

## 指令

<font color=red>红色</font>的指令为需要手动绑定账号的指令。

| 指令 | 说明 |
| ---- | ---- |
| $\text{/help}$ | 查看使用指南 |
| $\text{/bind}$ | 绑定账号 |
| $\text{xxx}$ 是什么歌 | 查询歌曲 |
| $\text{/dsb}$ [难度或定数] | 查询指定难度或定数的定数表 |
| $\text{/random}$ [一个或两个难度或定数] | 在指定范围内随机谱面 |
| $\text{/b30}$ | 查询 $\text{B30}$（不分版本） |
| $\text{/b50}$ | 查询 $\text{B30 + N20}$ |
| $\text{/max30}$ | 查询理论 $\text{B30}$ 表 |
| $\text{/max50}$ | 查询 $\text{B30 + N20}$ 理论 $\text{Rating}$ 表 |
| <font color=red>$\text{/list}$ [版本、难度或定数]</font> | 查询指定版本、难度或定数的谱面的所有分数 |
| `/list ult` 或 `/list ultima` | 查询所有 ULTIMA 谱面分数，按等级从高到低分组；追加 `-nolevel` 合并显示，分组标题为 `ULT` |
| <font color=red>$\text{/overpower level/version/genre}$</font> | 查询全曲 $\text{OVERPOWER}$ （只计算最高难度谱） <br> 参数为分类（等级，版本，曲目类型），默认为等级 |
| <font color=red>$\text{/ajc30 /aj30 /fc30}$</font> | 查询 $\text{AJC 30 / AJ 30 / FC 30}$ |
