#!/bin/bash
# Continuous test speech (no playback): normal pace, a pause inside a sentence, non-stop long speech.
set -eu; mkdir -p "$1"; cd "$1"
gen() { [ -s "$2" ] || say -v "$1" ${4:-} -o "$2" --file-format=WAVE --data-format=LEI16@16000 "$3" </dev/null; }
gen Samantha en.wav "Welcome back to the channel, everyone. Today we are going to talk about how batteries actually work. [[slnc 700]] I don't think that [[slnc 450]] they will be replaced any time soon. [[slnc 800]] This phone has a better camera, but the battery life is worse. [[slnc 900]] The company announced that it will hire three hundred people next year." &
gen Kyoko ja.wav "皆さん、こんにちは。今日は電池の仕組みについてお話しします。[[slnc 800]] この電池がすぐに無くなるとは [[slnc 450]] 思いません。[[slnc 800]] 新しいモデルは十二万円ですが、性能はとてもいいです。[[slnc 900]] ご視聴ありがとうございました。" &
gen Samantha en_long.wav "When engineers first started to design rechargeable batteries for small electronic devices they quickly discovered that the chemical reactions inside each cell would slowly damage the materials and that nobody could completely prevent this problem without making the battery much heavier and far more expensive than most customers were willing to accept at the time. That is why most phones still lose capacity after two years." "-r 190" &
gen Kyoko ja_long.wav "昨日の会議で部長が来月から新しいシステムを全ての部署に導入すると発表しましたが現場の担当者たちは準備の時間が足りないので予定通りに進めることはできないと考えていて私もこの計画がうまくいくとは思っていません。" "-r 190" &
wait; ls -la
