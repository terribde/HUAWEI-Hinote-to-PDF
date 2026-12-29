"""Double-click GUI, file-drop launch, and command-line entry point."""
from pathlib import Path
import argparse
import json
import os
import queue
import sys
import threading

from converter import VERSION, ConversionError, Options, available_output, convert


class App:
    def __init__(self, root, initial_files=()):
        import tkinter as tk
        from tkinter import ttk
        self.root, self.files = root, []
        self.events, self.busy = queue.Queue(), False
        self.output_dir = tk.StringVar()
        self.ink_only, self.width = tk.BooleanVar(value=False), tk.StringVar(value='1.0')
        self.omit_images = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value='准备就绪')
        root.title('HiNote → 矢量 PDF  ' + VERSION)
        root.geometry('860x730')
        root.minsize(760, 620)
        root.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(root)
        if 'vista' in style.theme_names():
            style.theme_use('vista')
        style.configure('.', font=('Microsoft YaHei UI', 10))
        style.configure('Title.TLabel', font=('Microsoft YaHei UI', 19, 'bold'))
        outer = ttk.Frame(root, padding=22)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='把原始笔迹保存为矢量 PDF', style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer, text='本地转换 · 普通笔记与无界笔记 · 放大清晰 · 自动避免覆盖').pack(anchor='w', pady=(7, 15))
        bar = ttk.Frame(outer)
        bar.pack(fill='x')
        self.add_button = ttk.Button(bar, text='添加 .hinote 文件', command=self.choose_files)
        self.add_button.pack(side='left')
        self.clear_button = ttk.Button(bar, text='清空列表', command=self.clear)
        self.clear_button.pack(side='left', padx=8)
        ttk.Label(bar, text='也可将文件拖到 EXE 图标上打开').pack(side='right')
        box = ttk.Frame(outer)
        box.pack(fill='both', pady=(9, 12))
        self.listbox = tk.Listbox(box, height=6, font=('Microsoft YaHei UI', 10), activestyle='none')
        scrollbar = ttk.Scrollbar(box, orient='vertical', command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        self.listbox.pack(side='left', fill='both', expand=True)
        dest = ttk.Frame(outer)
        dest.pack(fill='x')
        ttk.Label(dest, text='保存到').pack(side='left')
        self.dir_entry = ttk.Entry(dest, textvariable=self.output_dir)
        self.dir_entry.pack(side='left', fill='x', expand=True, padx=9)
        self.dir_button = ttk.Button(dest, text='选择文件夹', command=self.choose_directory)
        self.dir_button.pack(side='right')
        ttk.Label(outer, text='留空时保存到各原文件旁边；重名时自动添加序号。').pack(anchor='w', pady=(5, 12))
        options = ttk.LabelFrame(outer, text='转换选项', padding=10)
        options.pack(fill='x')
        self.ink_check = ttk.Checkbutton(options, text='仅导出笔迹（白底；舍弃全部文字、背景和其他附件）', variable=self.ink_only)
        self.ink_check.pack(anchor='w')
        self.image_check = ttk.Checkbutton(options, text='纯矢量：跳过原始图片（保留受支持的文字和背景）', variable=self.omit_images)
        self.image_check.pack(anchor='w', pady=(5, 0))
        width_row = ttk.Frame(options)
        width_row.pack(fill='x', pady=(7, 0))
        ttk.Label(width_row, text='笔迹粗细倍率').pack(side='left')
        self.width_spin = ttk.Spinbox(width_row, from_=.25, to=4, increment=.05, textvariable=self.width, width=7)
        self.width_spin.pack(side='left', padx=8)
        ttk.Label(width_row, text='默认 1.0；笔锋为重建效果').pack(side='left')
        ttk.Label(outer, wraplength=790, foreground='#685a35',
                  text='无界笔记自动合并为一张完整大画布。普通笔记支持已验证的 8 种笔刷；无界笔记已验证当前样例笔刷。保留图片时 PDF 含位图，笔锋为近似重建。').pack(anchor='w', pady=12)
        actions = ttk.Frame(outer)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='开始转换', command=self.start)
        self.start_button.pack(side='left')
        ttk.Label(actions, textvariable=self.status).pack(side='left', padx=15)
        self.progress = ttk.Progressbar(outer, mode='determinate')
        self.progress.pack(fill='x', pady=9)
        self.log = tk.Text(outer, height=8, wrap='word', font=('Microsoft YaHei UI', 9), state='disabled')
        self.log.pack(fill='both', expand=True)
        self.controls = [self.add_button, self.clear_button, self.dir_button, self.dir_entry,
                         self.ink_check, self.image_check, self.width_spin, self.start_button]
        self.add_files(initial_files)
        root.after(100, self.poll)

    def add_files(self, files):
        for value in files:
            path = Path(value).resolve()
            if path not in self.files:
                self.files.append(path)
                self.listbox.insert('end', str(path))
        self.status.set(f'已选择 {len(self.files)} 个文件')

    def choose_files(self):
        from tkinter import filedialog
        self.add_files(filedialog.askopenfilenames(title='选择华为笔记导出文件', filetypes=[('华为笔记', '*.hinote')]))

    def choose_directory(self):
        from tkinter import filedialog
        folder = filedialog.askdirectory(title='选择 PDF 保存位置')
        if folder:
            self.output_dir.set(folder)

    def clear(self):
        self.files.clear()
        self.listbox.delete(0, 'end')
        self.status.set('准备就绪')

    def append_log(self, message):
        self.log.configure(state='normal')
        self.log.insert('end', message + '\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def start(self):
        from tkinter import messagebox
        if not self.files:
            messagebox.showinfo('请选择文件', '先添加一个或多个 .hinote 文件。', parent=self.root)
            return
        try:
            width = float(self.width.get())
            if not .25 <= width <= 4:
                raise ValueError
        except ValueError:
            messagebox.showerror('粗细倍率无效', '请输入 0.25 到 4 之间的数字。', parent=self.root)
            return
        opts = Options(ink_only=self.ink_only.get(), width_multiplier=width, omit_images=self.omit_images.get())
        directory = self.output_dir.get().strip()
        self.busy = True
        for control in self.controls:
            control.configure(state='disabled')
        self.progress.configure(maximum=len(self.files), value=0)
        self.status.set('正在转换…')
        if opts.ink_only:
            self.append_log('模式：仅笔迹。文字、背景和其他附件不会进入 PDF。')
        def work():
            success = 0
            for i, source in enumerate(list(self.files), 1):
                self.events.put(('log', f'正在读取：{source.name}'))
                try:
                    output = available_output(Path(directory) if directory else source.parent, source.stem)
                    result = convert(source, output, opts, lambda page, total: self.events.put(('status', f'{source.name} · 第 {page}/{total} 页')))
                    success += 1
                    self.events.put(('log', f'成功：{result["pages"]} 页，{result["strokes"]} 条笔画\n保存到：{output}'))
                    for warning in result['warnings']:
                        self.events.put(('log', '提示：' + warning))
                except Exception as exc:
                    self.events.put(('log', f'失败：{source.name}\n原因：{exc}'))
                self.events.put(('progress', i))
            self.events.put(('done', (success, len(self.files))))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == 'log':
                    self.append_log(data)
                elif kind == 'status':
                    self.status.set(data)
                elif kind == 'progress':
                    self.progress.configure(value=data)
                elif kind == 'done':
                    self.busy = False
                    for control in self.controls:
                        control.configure(state='normal')
                    success, total = data
                    self.status.set(f'完成：成功 {success}，失败 {total - success}')
                    self.append_log('本轮转换结束。')
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def close(self):
        if self.busy:
            from tkinter import messagebox
            messagebox.showinfo('正在转换', '请等待本轮转换完成后再关闭，避免中断文件写入。', parent=self.root)
        else:
            self.root.destroy()


def cli(argv):
    parser = argparse.ArgumentParser(description='华为 hinote 矢量 PDF 转换器（保守格式支持）')
    parser.add_argument('files', nargs='+', type=Path)
    parser.add_argument('--output-dir', type=Path, help='输出目录；默认各原文件旁边')
    parser.add_argument('--ink-only', action='store_true', help='仅笔迹；明确舍弃文字、背景及非笔迹附件')
    parser.add_argument('--width', type=float, default=1.0, help='粗细倍率 0.25–4')
    parser.add_argument('--font', help='含中文的 TrueType TTF/TTC 字体')
    parser.add_argument('--omit-images', action='store_true', help='纯矢量：跳过图片，保留受支持文字和背景')
    parser.add_argument('--report', type=Path, help='JSON 运行报告（不覆盖已有文件）')
    args = parser.parse_args(argv)
    if args.report and args.report.exists():
        if sys.stderr:
            print('报告文件已存在，未执行转换。', file=sys.stderr)
        return 2
    results = []
    for source in args.files:
        try:
            output = available_output(args.output_dir or source.parent, source.stem)
            result = convert(source, output, Options(args.ink_only, args.width, args.font, args.omit_images))
            result['success'] = True
        except Exception as exc:
            result = dict(source=str(source), success=False, error=str(exc))
        results.append(result)
    summary = dict(version=VERSION, results=results)
    encoded = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        with args.report.open('x', encoding='utf-8') as stream:
            stream.write(encoded)
    if sys.stdout:
        print(encoded)
    return 0 if all(r['success'] for r in results) else 1


def main():
    argv = sys.argv[1:]
    if '--cli' in argv:
        argv.remove('--cli')
        return cli(argv)
    if '--version' in argv:
        if sys.stdout:
            print(VERSION)
        return 0
    import tkinter as tk
    root = tk.Tk()
    App(root, argv)
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
