# 迴龍房屋監控 Dashboard

公開、唯讀的迴龍站周邊房屋監控頁面。

## 資料來源

- 本機 Excel：`~/Library/CloudStorage/SynologyDrive-HermesAgent/Houses/迴龍物件追蹤.xlsx`
- `data/properties.json` 是 Excel 各工作表的匯出結果（不含 Excel 原檔本身），供前端讀取；欄位不做白名單篩選，因此也包含指紋、座向等前端目前未顯示的欄位。
- 目前資料由房屋監控爬蟲匯出，包含信義房屋、永慶房屋與台灣房屋。
- 匯出時會保守群組跨仲介的同戶刊登；原始 Excel 不會被改寫。只有同社區訊號、已確認同樓層與同建坪，且權狀拆分或地址／開價／屋齡交叉吻合的刊登才會合併為「高度可能同戶」。同組任兩筆若有已知樓層、總樓層、社區或登記坪數衝突，即使第三筆都相似也不合併；樓層缺值也不合併。

## 本機更新資料

在房屋監控流程完成後重新匯出。若 Excel 資料未變動，匯出器不會建立新的 Git 提交或觸發 Vercel 部署：

```bash
source ~/.hermes/venvs/web-clipper/bin/activate
python3 scripts/export_excel.py
```

匯出的卡片會保留各仲介的原始連結與判定理由；欄位不足、證據不夠的物件維持分開，不會因為標題或格局相似而合併。

## 本機預覽

```bash
python3 -m http.server 4173
```

開啟 <http://localhost:4173>。

## 部署

這是純靜態網站，可直接連接 GitHub 後由 Vercel 自動部署。
## 資料與部署位置

正式排程與 Dashboard checkout 都在 `~/.hermes`：

- 監控程式：`~/.hermes/profiles/argus/scripts/huilong_watch.py`
- 排程入口：`~/.hermes/scripts/huilong_watch.sh`
- Dashboard：`~/.hermes/huilong-property-watch`

請勿再以 `~/huilong-property-dashboard` 作為排程發布來源；該舊 clone 可暫留作備份，但不應執行同步腳本。

## 多來源資料

Excel 的 `架上` 工作表是一戶一列（爬蟲已按指紋併過），`來源明細` 則是一個網站刊登一列，保存物件指紋、網站、來源物件編號、網址、狀態與最後確認時間。Dashboard 的來源連結規則：

- 每張卡片一定接回「同一刊登網址」在 `來源明細` 的紀錄，狀態照實呈現（架上列若已被來源明細標成已下架，就顯示已下架，不沿用也不篡改）。
- 其他仲介的刊登只在原始 `指紋` 含有明確樓層（例如 `社區|14/28|3f2h2w`）且狀態與本表一致（架上表取架上、已下架表取已下架）時才掛上；指紋樓層缺值（例如 `興富發捷仕堡||2f2h1w`）時只留該刊登自己的網址，避免把 2 樓的連結掛到 26 樓卡片。
- 來源明細只有網站、沒有網址的紀錄（`連結: null`）仍會標記為「網址未保存」，不猜網址。
- 已知樓層低於監控下限（預設 6 樓，`HUILONG_MIN_FLOOR`）的資料不列入「目前架上」，匯出不改寫 Excel 或新增下架紀錄；樓層無法確認的列保留，前端顯示「未確認」。

捷仕堡的永慶刊登 7198387（2/28）與 7555335（26/28）已按原始刊登逐筆核對；匯出時只針對這兩個網址補缺漏樓層。監控抓取與 Excel 資料仍由 Argus 管理。

回歸測試：`env -u PYTHONPATH ~/.hermes/venvs/web-clipper/bin/python -m unittest discover -s scripts`（需要 openpyxl）。
