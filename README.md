# Ku2uka Bot 使用指南

## 单曲信息图片资源

单曲信息页使用 `data/plugin_data/astrbot_plugin_chunithm_bot/bgs/verse_bg.png`（图三）作为背景，标题、面板、边框和难度标签由代码绘制，自动适配四谱及含 ULTIMA 的五谱布局，不再需要 `song_info_bg_1.png` 和 `song_info_bg_2.png`，也不绘制作者水印。其他功能使用的 `general_bg.png` 保持不变。

字体放在同级 `fonts` 目录：`OPPO Sans 4.0.ttf`（需支持 Regular、Medium、SemiBold 字重）、`LINESeedJP_TTF_Bd.ttf` 和 `LXGWWenKai-Medium.ttf`。

## 账号绑定

目前只支持落雪 (https://maimai.lxns.net)。

一些功能无需手动绑定账号，只需要在 落雪官网 $\rightarrow$ 账号详情 $\rightarrow$ 第三方应用 $\rightarrow$ 第三方账号绑定 中绑定 $\text{QQ}$ 号即可。

一些功能需要手动绑定账号。与 $\text{bot}$ **私聊**发送“$\text{/bind}$”即可。

## 指令

<font color=red>红色</font>的指令为需要手动绑定账号的指令。

| 指令 | 说明 |
| ---- | ---- |
| $\text{/help}$ | 查看使用指南 |
| $\text{/bind}$ | 绑定账号 |
| $\text{xxx}$ 是什么歌 | 查询歌曲 |
| $\text{/dsb}$ [难度或定数] | 查询指定难度或定数的定数表 |
| $\text{/random}$ [一个或两个难度或定数] | 在指定范围内随机谱面 |
| $\text{/b30}$ 或 $\text{/b50}$ | 查询 $\text{B30 + N20}$ |
| $\text{/max30}$ 或 $\text{/max50}$ | 查询理论 $\text{Rating}$ 表 |
| <font color=red>$\text{/list}$ [版本、难度或定数]</font> | 查询指定版本、难度或定数的谱面的所有分数 |
| <font color=red>$\text{/overpower level/version/genre}$</font> | 查询全曲 $\text{OVERPOWER}$ （只计算最高难度谱） <br> 参数为分类（等级，版本，曲目类型），默认为等级 |

## B30 图片资源

B30/N20 图片同样使用 `bgs/verse_bg.png`，代码会将横版背景逆时针旋转 90 度并适配 1800×2400 画布，无需另备竖版背景或 `b30.png`。昵称框、Rating 渐变条、分区标题及 50 张带阴影卡片均动态绘制。
