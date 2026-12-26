-- 「LiveDub 配對碼」：放在伺服器桌面的小工具。
-- 建置：osacompile -o ~/Desktop/"LiveDub 配對碼.app" scripts/pairing-helper.applescript
-- 伺服器不在 ~/yt-live-translate 時，修改下一行。
property ytt : "$HOME/yt-live-translate/ytt"

set myMac to "自己的 Mac（配對碼）"
set friend to "朋友（邀請碼）"
set myPhone to "我的 iPhone（劇院模式）"
set stopOne to "停用一組邀請碼"
set choice to choose from list {myMac, friend, myPhone, stopOne} with title "LiveDub 配對碼" with prompt "要給誰使用？" default items {myMac}
if choice is false then return
set choice to item 1 of choice

try
	if choice is myMac then
		set pin to do shell script ytt & " pair | tr -cd 0-9 | tail -c 8"
		if (length of pin) is not 8 then error "請確認翻譯服務是否運作中"
		my showCode(pin, "8 位數配對碼，30 分鐘內有效。在要使用的 Mac 開啟 LiveDub 輸入。")
	else if choice is friend then
		set who to text returned of (display dialog "朋友的稱呼（只有您看得到）：" default answer "" with title "LiveDub 配對碼")
		set output to do shell script ytt & " invite new --name " & quoted form of who
		my showCode(my codeIn(output), output & return & return & "一台裝置、7 天、每天 120 分鐘。傳給朋友後，打開 LiveDub 就能一鍵連線。")
	else if choice is myPhone then
		set output to do shell script ytt & " invite new --owner --name iPhone"
		my showCode(my codeIn(output), output & return & return & "在 iPhone 打開劇院網址並輸入。")
	else
		set code to text returned of (display dialog "要停用的邀請碼或 id（ytt invite list 可查看）：" default answer "LD-" with title "LiveDub 配對碼")
		display dialog (do shell script ytt & " invite revoke " & quoted form of code) with title "LiveDub 配對碼" buttons {"好"} default button 1
	end if
on error message number n
	if n is not -128 then display dialog "無法完成：" & return & message with title "LiveDub 配對碼" buttons {"好"} default button 1
end try

on codeIn(output)
	return do shell script "printf %s " & quoted form of output & " | grep -oE 'LD-[0-9A-Z]{4}-[0-9A-Z]{4}(@[^ ]+)?' | head -1"
end codeIn

on showCode(code, explanation)
	set answer to display dialog code & return & return & explanation with title "LiveDub 配對碼" buttons {"關閉", "複製"} default button "複製"
	if button returned of answer is "複製" then set the clipboard to code
end showCode
