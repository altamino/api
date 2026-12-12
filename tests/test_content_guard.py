import unicodedata
from unittest import TestCase

from helpers.content_guard import looks_like_crash_text


class CrashTextTests(TestCase):
    def test_allows_real_scripts(self):
        samples = {
            "hindi": "नमस्ते दोस्तों, आज मैं आपको अपनी कहानी सुनाता हूँ। यह कहानी बहुत पुरानी है "
            "और इसमें राजा रानी की बातें हैं। उन्होंने कहा कि हमें मिलकर काम करना चाहिए।",
            "bengali": "আমি বাংলায় গান গাই, আমি বাংলার গান গাই, আমার সোনার বাংলা আমি তোমায় ভালোবাসি",
            "arabic": "بِسْمِ اللَّهِ الرَّحْمَٰنِ الرَّحِيمِ الْحَمْدُ لِلَّهِ رَبِّ الْعَالَمِينَ",
            "thai": "สวัสดีครับ วันนี้ผมจะมาเล่าเรื่องที่น่าสนใจให้ฟัง ที่นี่คือที่ที่ดีที่สุด",
            "hebrew": "בְּרֵאשִׁית בָּרָא אֱלֹהִים אֵת הַשָּׁמַיִם וְאֵת הָאָרֶץ",
            "vietnamese_nfd": unicodedata.normalize("NFD", "Tiếng Việt rất đẹp"),
        }
        for name, text in samples.items():
            with self.subTest(name):
                self.assertFalse(looks_like_crash_text(text * 20))

    def test_allows_decorated_text(self):
        samples = {
            "strike": "s̶t̶r̶i̶k̶e̶t̶h̶r̶o̶u̶g̶h̶ text",
            "underline": "u̲n̲d̲e̲r̲l̲i̲n̲e̲d̲ title",
            "keycaps": "1️⃣ 2️⃣ 3️⃣ 4️⃣ 5️⃣ 6️⃣ 7️⃣ 8️⃣ 9️⃣ 🔟 0️⃣ #️⃣ steps",
            "emoji_zwj": "👨‍👩‍👧‍👦 👩‍💻 🏳️‍🌈 " * 5,
            "flags": "🏴󠁧󠁢󠁥󠁮󠁧󠁿 🏴󠁧󠁢󠁳󠁣󠁴󠁿 🏴󠁧󠁢󠁷󠁬󠁳󠁿",
        }
        for name, text in samples.items():
            with self.subTest(name):
                self.assertFalse(looks_like_crash_text(text))

    def test_allows_invisible_spacing(self):
        samples = {
            "zwsp_lines": "\n​\n".join(f"paragraph {i}" for i in range(30)),
            "lrm_lines": "‎\n".join(f"line {i}" for i in range(30)),
            "word_joiner": "⁠ ".join(["word"] * 30),
            "soft_hyphen": "super­cali­fragi­listic " * 10,
            "rtl_embedding": "‫שלום‬ " * 30,
            "only_zwsp": "​",
            "private_use": " " * 20 + "logo",
            "unassigned": "\U000e0080 " * 20 + "new emoji",
        }
        for name, text in samples.items():
            with self.subTest(name):
                self.assertFalse(looks_like_crash_text(text))

    def test_blocks_crash_text(self):
        samples = {
            "zalgo": "Z̷̧̢̛̤̺̖̬̙̤̘̓̈́͂̈́̊̋͝a̸̢̛̜̗̞̙̫̹̋̄͊̈́͑͘l̴̢̧̤̻̮̪̉̃̓̄g̶̡̛̗͚̙̮̀̈́̾͘ͅo̵̢̖̤̥̓̓",
            "mark_tower": "a" + "́" * 30,
            "dense_marks": "".join(c + "̀́̂̃̄" for c in "crashing text"),
            "invisible_run": "hi" + "​" * 40,
            "bidi_run": "x" + "‮" * 40,
            "joiner_spam": "a" + "‍" * 100,
            "ascii_controls": "boom" + "\x00" * 20,
        }
        for name, text in samples.items():
            with self.subTest(name):
                self.assertTrue(looks_like_crash_text(text))
