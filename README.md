# TencentCloud

腾讯云 38 元轻量应用服务器（4核4G3M，300GB 月流量）秒杀脚本。直接调 API，不模拟点击。

旧版每天都要去开发者工具里手抄 `BUSSID` / `ACTIVITY_ID` / `GOODS_ACT_ID` / 场次时间，**新版这些全部自动获取，登录也自动完成**。

## 一、它现在会自动做什么

| 以前要手动做的 | 现在 |
| --- | --- |
| 从浏览器复制 Cookie | 第一次运行弹一次浏览器登录，之后自动复用 + 静默刷新 |
| 手抄 `ACTIVITY_ID` | 打开活动页（自动跟随 302 跳转）解析出来，写回 `config.json` |
| 每天手抄 `BUSSID` | 调 `query-seckill-by-date` 拿到每场的 `id` |
| 手抄 `GOODS_ACT_ID` | 从场次的 `sales` 里按商品关键字匹配出 `act_id` |
| 手抄 `FROMURL` | 用自动解析到的真实活动页地址 |
| 手抄地域 | 从商品的 `regionMap` 里取活动实际开放的地域 |
| 手抄下单参数 | 用商品自带的 `defaultGoodsParam` |

## 二、安装

```bash
pip install aiohttp playwright
```

Playwright 不需要 `playwright install`：脚本会直接调度本机已装的 **Chrome / Edge**（找不到才回退到 playwright 自带内核）。

## 三、用法

```bash
python TencentCloud.py --login        # 只登录并保存 Cookie
python TencentCloud.py --list         # 列出未来 7 天所有场次（不用登录也能看）
python TencentCloud.py --discover     # 自动取参并打印，不下单
python TencentCloud.py                # 自动登录 + 自动取参 + 等下一场开抢
```

常用参数：

```bash
python TencentCloud.py --time 15:00:00     # 只抢 15:00 那场
python TencentCloud.py --region 1,4,8      # 广州/上海/北京都试（活动没开放的会自动剔除）
python TencentCloud.py --page <活动页URL>   # 自动找不到活动时手动指定
python TencentCloud.py --no-login          # 不弹浏览器，只用已保存的 Cookie
```

跑一次 `--list` 的输出示例：

```
[*] 自动找到活动 ID: 166111704417621
    活动页: https://cloud.tencent.com/act/pro/double11-202611?page=featured-202607
    已写回 config.json，下次直接复用（期间不再开浏览器）

[*] activity_id = 166111704417621
[*] 未来 7 天共 12 场
  2026-12-27 10:00:00-12:00:00  场次id=25629   未开始   ✅目标商品 act_id=1996855673581677
  2026-12-27 15:00:00-18:00:00  场次id=25606   未开始   ✅目标商品 act_id=1996855673581677
  ...
```

## 四、配置文件 `config.json`

第一次运行会自动生成，一般不用改：

```json
{
  "activity_page": "https://cloud.tencent.com/act/pro/warmup-202606",
  "activity_id": 166111704417621,
  "activity_url": "https://cloud.tencent.com/act/pro/double11-202611?page=featured-202607",
  "goods_product": "lighthouse_v5",
  "goods_keywords": ["bundle_budget_mc_lg4_01", "4核4G3M", "4核4G"],
  "regions": [1],
  "session_time": null,
  "advance_ms": 1500,
  "interval_ms": 100,
  "max_fire_seconds": 180,
  "cookie": ""
}
```

- `goods_product` 精确匹配商品的 `product_name`，`goods_keywords` 命中任意一个即可（比如想抢别的机型，改这两项就行）。
- `regions`：1=广州 4=上海 8=北京，只保留活动实际开放的。
- `session_time`：`null` 表示从最近一场开始一场场往下抢；填 `"10:00:00"` 就只抢这个时间开场的。
- `advance_ms` / `interval_ms`：提前量和请求间隔，默认值就是原来成功抢到时用的参数。
- `cookie`：想手动粘贴 Cookie 就填这里，留空则用自动保存的登录态。

## 五、登录态是怎么保存的

- 第一次运行（或登录过期）时会弹出 Chrome，你扫码/输密码后**停在页面就行**，脚本会自己检测到登录成功并保存。
- 判断依据是页面里实际调一次 `/dianshi/check-login` 拿到 `code=0`，不是只看 `skey` cookie 是否存在（未登录时站点也会先种一个 skey，旧逻辑会被骗过）。
- 登录态存在两处：项目下的 `.browser_profile/`（浏览器完整配置）和 `cookies.json`（Cookie 快照）。
- 之后每次运行先校验 `cookies.json`；失败就用 `.browser_profile/` 静默刷新一次；只有都失效才会再弹浏览器。
- 想换账号：删掉 `.browser_profile/` 和 `cookies.json` 再运行。

## 六、运行日志

```
[*] 登录态有效（复用已保存的 Cookie）
[*] 使用已缓存的活动 ID: 166111704417621
[*] 服务器时间校准: 本地偏移 +37ms
[*] 锁定 2 场：2026-12-27 10:00:00, 2026-12-27 15:00:00

==========================================================
[*] 场次: 2026-12-27 10:00:00 - 12:00:00   场次id(BUSSID)=25629
[*] 商品: 日常大促-秒杀-轻量 4核4G3M$开箱即用，高带宽
[*] act_id(GOODS_ACT_ID)=1996855673581677   activity_id=166111704417621
[*] 地域: 广州
[*] 触发时间: 09:59:58.500（提前 1500ms，间隔 100ms）
==========================================================

[!] 时间到，开始派发抢购请求…
[10:00:02.155] [任务#5] 广州 -> code=1100110  正在执行其他操作，请稍候再试
[10:00:02.582] [任务#26] 广州 -> code=408  系统访问频率过快，请稍后再试
...

[10:00:03.709] [任务#4] 🎉 抢购成功! 地域: 广州
{
  "code": 0,
  "msg": "ok",
  "data": {
    "deal_names": ["202606****************1"],
    "big_deal_no": "202606****************51",
    "seqId": "0*******************"
  }
}
[*] 抢购成功，请 60 分钟内付款，超时订单会释放。
```

## 七、下单成功截图（请在一小时内付款）

![抢购成功截图](figure1.png)

## 八、付款截图

![付款成功截图](figure2.png)

## 九、说明

- 常见返回码：`1100110` = 正在执行其他操作（正常，说明服务端在处理），`408` = 频率过快（正常，继续打就行），`code=0` = 抢到了。
- 抢到后必须在 60 分钟内付款，超时订单释放，占用购买资格。
- 活动每月换页，脚本会自动跟随跳转；如果某个月连活动页都换了名字，用 `--page` 指定一次即可。
- 本脚本仅用于个人按活动规则抢购自用服务器，请勿用于批量/代抢等违规用途。
