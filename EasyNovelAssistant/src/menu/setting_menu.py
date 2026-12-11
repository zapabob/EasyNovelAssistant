import tkinter as tk
import tkinter.font as font
from tkinter import messagebox, simpledialog

from strata_backend import DEFAULT_STRATA_PORT


class SettingMenu:

    def __init__(self, form, ctx):
        self.form = form
        self.ctx = ctx

        self.menu = tk.Menu(form.win, tearoff=False)
        self.form.menu_bar.add_cascade(label="設定", menu=self.menu)
        self.menu.configure(postcommand=self._on_menu_open)

    def _on_menu_open(self):
        self.menu.delete(0, tk.END)

        cmd = lambda: self._set_name("char_name", "キャラ名")
        self.menu.add_command(label=f'キャラ名: {self.ctx["char_name"]}', command=cmd)

        cmd = lambda: self._set_name("user_name", "ユーザー名")
        self.menu.add_command(label=f'ユーザー名: {self.ctx["user_name"]}', command=cmd)

        self.menu.add_separator()

        self.backend_var = tk.StringVar(value=self.ctx.kobold_cpp.backend)
        backend_menu = tk.Menu(self.menu, tearoff=False)
        self.menu.add_cascade(
            label=f"LLMバックエンド: {self.ctx.kobold_cpp.display_backend_name()}",
            menu=backend_menu,
        )
        backend_menu.add_radiobutton(
            label="KoboldCpp",
            variable=self.backend_var,
            value="koboldcpp",
            command=lambda: self._set_backend("koboldcpp"),
        )
        backend_menu.add_radiobutton(
            label="Hypura",
            variable=self.backend_var,
            value="hypura",
            command=lambda: self._set_backend("hypura"),
        )
        backend_menu.add_radiobutton(
            label="Strata",
            variable=self.backend_var,
            value="strata",
            command=lambda: self._set_backend("strata"),
        )

        hypura_path = self.ctx["hypura_path"] or "(PATH を使用)"
        self.menu.add_command(
            label=f"Hypura 実行ファイル: {hypura_path}",
            command=self._set_hypura_path,
        )

        strata_path = self.ctx["strata_path"] or "(PATH を使用)"
        self.menu.add_command(
            label=f"Strata 実行ファイル: {strata_path}",
            command=self._set_strata_path,
        )

        strata_profile = self.ctx["strata_profile"] or "(未設定)"
        self.menu.add_command(
            label=f"Strata プロファイル: {strata_profile}",
            command=self._set_strata_profile,
        )

        strata_base_url = self.ctx["strata_base_url"] or "(自動検出)"
        self.menu.add_command(
            label=f"Strata 接続先URL: {strata_base_url}",
            command=self._set_strata_base_url,
        )

        strata_api_key = "設定済み" if self.ctx["strata_api_key"] else "(なし)"
        self.menu.add_command(
            label=f"Strata APIキー: {strata_api_key}",
            command=self._set_strata_api_key,
        )

        strata_port = self.ctx["strata_port"]
        strata_port_label = strata_port if strata_port else f"(既定: {DEFAULT_STRATA_PORT})"
        self.menu.add_command(
            label=f"Strata サーバーポート: {strata_port_label}",
            command=self._set_strata_port,
        )

        self.menu.add_separator()

        def _set_font(f):
            self.ctx["text_area_font"] = f
            self.form.input_area.apply_text_setting()
            self.form.gen_area.apply_text_setting()
            self.form.output_area.apply_text_setting()

        font_menu = tk.Menu(self.menu, tearoff=False)

        self.menu.add_cascade(label=f'フォント（↑↓キー利用可）: {self.ctx["text_area_font"]}', menu=font_menu)
        for font_family in font.families():
            check_var = tk.BooleanVar(value=self.ctx["text_area_font"] == font_family)

            font_menu.add_checkbutton(
                label=font_family, variable=check_var, command=lambda f=font_family, _=check_var: _set_font(f)
            )

        def _set_font_size(fons_size):
            self.ctx["text_area_font_size"] = fons_size
            self.form.input_area.apply_text_setting()
            self.form.gen_area.apply_text_setting()
            self.form.output_area.apply_text_setting()

        font_size_menu = tk.Menu(self.menu, tearoff=False)
        self.menu.add_cascade(label=f'フォントサイズ: {self.ctx["text_area_font_size"]}', menu=font_size_menu)

        font_sizes = [8, 9, 10, 11, 12, 14, 16, 18, 20, 22, 24, 26, 28, 36, 48, 72]
        for font_size in font_sizes:
            check_var = tk.BooleanVar(value=self.ctx["text_area_font_size"] == font_size)

            font_size_menu.add_checkbutton(
                label=font_size, variable=check_var, command=lambda fs=font_size, _=check_var: _set_font_size(fs)
            )

        self.menu.add_separator()

        def _set_invert_color():
            fg = self.ctx["foreground_color"]
            self.ctx["foreground_color"] = self.ctx["select_background_color"]
            self.ctx["select_background_color"] = fg
            sel_fg = self.ctx["select_foreground_color"]
            self.ctx["select_foreground_color"] = self.ctx["background_color"]
            self.ctx["background_color"] = sel_fg
            self.form.input_area.apply_text_setting()
            self.form.gen_area.apply_text_setting()
            self.form.output_area.apply_text_setting()

        self.menu.add_command(label="テーマカラーの反転", command=_set_invert_color)

    def _set_name(self, who, who_label):
        name = self.ctx[who]

        name = simpledialog.askstring(
            f"{who_label}設定",
            f"サンプルなどで使用する{who_label}を入力してください。",
            initialvalue=name,
            parent=self.form.win,
        )
        if name is None:
            return
        elif name != "":
            self.ctx[who] = name

    def _set_backend(self, backend):
        self.ctx.kobold_cpp.set_backend(backend)
        self.form.update_title()

    def _set_hypura_path(self):
        current = self.ctx["hypura_path"] or ""
        hypura_path = simpledialog.askstring(
            "Hypura 実行ファイル設定",
            "Hypura 実行ファイルのパスを入力してください。\n空欄にすると PATH 上の hypura を探します。",
            initialvalue=current,
            parent=self.form.win,
        )
        if hypura_path is None:
            return

        self.ctx["hypura_path"] = hypura_path.strip()
        self.form.update_title()

    def _set_strata_path(self):
        current = self.ctx["strata_path"] or ""
        strata_path = simpledialog.askstring(
            "Strata 実行ファイル設定",
            "Strata 実行ファイルのパスを入力してください。\n"
            "strata.cmd / strata.py などのパスや、それらを含むフォルダを指定できます。\n"
            "空欄にすると PATH 上の strata を使います。",
            initialvalue=current,
            parent=self.form.win,
        )
        if strata_path is None:
            return

        self.ctx["strata_path"] = strata_path.strip()
        self.form.update_title()

    def _set_strata_profile(self):
        current = self.ctx["strata_profile"] or ""
        strata_profile = simpledialog.askstring(
            "Strata プロファイル設定",
            "`strata serve --profile` に渡す run config json を指定してください。\n"
            "ファイル名だけを指定した場合は\n"
            "%LOCALAPPDATA%\\Strata\\install の中から探します。",
            initialvalue=current,
            parent=self.form.win,
        )
        if strata_profile is None:
            return

        self.ctx["strata_profile"] = strata_profile.strip()
        self.form.update_title()

    def _set_strata_base_url(self):
        current = self.ctx["strata_base_url"] or ""
        strata_base_url = simpledialog.askstring(
            "Strata 接続先URL設定",
            "起動済み Strata サーバーの OpenAI 互換 API の URL を入力してください。\n"
            "例: http://127.0.0.1:8095\n"
            "空欄にすると ready ファイルから起動中のサーバーを自動検出します。",
            initialvalue=current,
            parent=self.form.win,
        )
        if strata_base_url is None:
            return

        self.ctx["strata_base_url"] = strata_base_url.strip()
        self.form.update_title()

    def _set_strata_api_key(self):
        current = self.ctx["strata_api_key"] or ""
        strata_api_key = simpledialog.askstring(
            "Strata APIキー設定",
            "Strata サーバーが要求する API キーを入力してください。\n"
            "サーバー側で API キーを設定していない場合は空欄のままで構いません。",
            initialvalue=current,
            parent=self.form.win,
        )
        if strata_api_key is None:
            return

        self.ctx["strata_api_key"] = strata_api_key.strip()
        self.form.update_title()

    def _set_strata_port(self):
        current = self.ctx["strata_port"]
        strata_port = simpledialog.askstring(
            "Strata サーバーポート設定",
            "自分で Strata サーバーを起動するときのポート番号を入力してください。\n"
            "空欄にすると既定値を使います。",
            initialvalue=current if current is not None else "",
            parent=self.form.win,
        )
        if strata_port is None:
            return

        strata_port = strata_port.strip()
        if strata_port == "":
            self.ctx["strata_port"] = None
            self.form.update_title()
            return

        try:
            self.ctx["strata_port"] = int(strata_port)
        except ValueError:
            messagebox.showerror(
                "Strata サーバーポート設定",
                "ポート番号は整数で入力してください。",
                parent=self.form.win,
            )
            return
        self.form.update_title()
