# 微信主包体积检查

2026-11-26 的上传报错中，微信编译后的主包为 2,102,550 字节，超过 2,097,152 字节。此前 1.8 MiB 的源文件预算不足以覆盖微信编译开销。

将仅由对应分包使用的组件放入分包内：订单的 CommerceOrderDetail、CommerceOrders、PlanOrderControls；地址的 AddressForm、CommerceAddresses；商城的 CommerceShop。共享组件继续放在公共 components 目录。页面地址和业务逻辑保持原样。

本地源文件检查预算调整为 1.7 MiB，输出 `source-estimate-only`。它不代表上传检查通过。发布前还须使用微信官方预览返回的包体积核对主包、全部分包和总包：

```powershell
& '<微信开发者工具目录>/cli.bat' preview --project '<小程序目录>' --info-output '<包目录外的 preview-info.json>'
node scripts/check-miniapp-size.mjs '<小程序目录>' --wechat-info '<preview-info.json>'
```

必须针对待交付目录执行预览，并保持目录在预览和交付之间不变。预览结果应保存在包目录外。检查通过输出 `wechat-compiled`，归档时同时保存文件哈希与官方结果，防止把其他构建的结果当作当前结果。

本次现用包官方预览主包为 1,997,874 字节，余量 99,278 字节。源码构建及 63 项相关测试通过。现用包采用逐文件迁移和引用修正；其他文件逐一比对哈希保留，旧文件、旧 ZIP 与旧构建记录均已备份。
