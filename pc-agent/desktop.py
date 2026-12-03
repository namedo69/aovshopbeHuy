"""ChaySK receiver GUI. Tk main thread; all network/journal work in one worker."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from buff_like import Bridge, ApiError, journal_lock, receive_loop

STATE_PATH = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'ChaySKBuffLike' / 'state.json'
LABELS = {'queued': 'Chờ PC nhận', 'claimed': 'PC đã nhận', 'running': 'Đang chạy',
          'needs_review': 'Lỗi / cần kiểm tra', 'completed': 'Hoàn thành', 'deleted': 'Đã xóa',
          'refunded': 'Đã hoàn tiền', 'cancelled': 'Đã hủy'}


class Desktop:
    def __init__(self, root, state_path=STATE_PATH):
        self.root = root
        self.state_path = Path(state_path)
        self.events = queue.Queue()
        self.worker = None
        self.stop_event = threading.Event()
        self.closing = False
        self.rows = {}
        self.root.title('ChaySK • Nhận đơn Like Trang Cá Nhân • v8')
        self.root.geometry('1180x790')
        self.root.minsize(960, 660)
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('TFrame', background='#f3f5fa')
        style.configure('TLabel', background='#f3f5fa', foreground='#172033', font=('Segoe UI', 10))
        style.configure('Title.TLabel', font=('Segoe UI', 19, 'bold'))
        style.configure('TButton', font=('Segoe UI', 10), padding=(12, 7))
        style.configure('Treeview', font=('Segoe UI', 10), rowheight=31)
        style.configure('Treeview.Heading', font=('Segoe UI', 10, 'bold'))
        outer = ttk.Frame(root, padding=20)
        outer.pack(fill='both', expand=True)
        ttk.Label(outer, text='CHAYSK  /  NHẬN ĐƠN LIKE', style='Title.TLabel').pack(anchor='w')
        ttk.Label(outer, text='Trang cá nhân · Không cần chia sẻ bài · Tự nối lại web · Giữ tiến độ khi khởi động lại').pack(anchor='w', pady=(4, 16))
        form = ttk.LabelFrame(outer, text=' Kết nối ', padding=12)
        form.pack(fill='x')
        self.email = tk.StringVar()
        self.password = tk.StringVar()
        self.port = tk.StringVar(value='18802')
        self.max_jobs = tk.StringVar(value='10')
        self.backend = tk.StringVar(value='https://api.chaysk.com')
        fields = [('Email admin', self.email, 31), ('Mật khẩu', self.password, 24),
                  ('Cổng engine', self.port, 10), ('Số đơn tối đa', self.max_jobs, 10)]
        self.inputs = []
        for col, (label, var, width) in enumerate(fields):
            ttk.Label(form, text=label).grid(row=0, column=col, sticky='w', padx=6)
            entry = ttk.Entry(form, textvariable=var, width=width, show='•' if col == 1 else '')
            entry.grid(row=1, column=col, sticky='ew', padx=6, pady=(4, 9))
            self.inputs.append(entry)
        ttk.Label(form, text='Web backend').grid(row=2, column=0, sticky='w', padx=6)
        entry = ttk.Entry(form, textvariable=self.backend)
        entry.grid(row=3, column=0, columnspan=2, sticky='ew', padx=6, pady=4)
        self.inputs.append(entry)
        self.start_button = ttk.Button(form, text='Kết nối & nhận đơn', command=self.start)
        self.start_button.grid(row=3, column=2, padx=6)
        self.stop_button = ttk.Button(form, text='Dừng receiver', command=self.stop, state='disabled')
        self.stop_button.grid(row=3, column=3, padx=6)
        for col in range(2): form.columnconfigure(col, weight=1)
        self.web_status = tk.StringVar(value='WEB: Chưa kết nối')
        self.engine_status = tk.StringVar(value='ENGINE: Mở AutoBuffTrangCaNhan, nạp acc, dùng cổng 18802')
        self.count_status = tk.StringVar(value='Chưa nhận đơn')
        for var in (self.web_status, self.engine_status, self.count_status):
            ttk.Label(outer, textvariable=var, wraplength=1100).pack(anchor='w', pady=(7, 0))
        ttk.Label(outer, text='ĐƠN TRÊN MÁY NÀY', font=('Segoe UI', 11, 'bold')).pack(anchor='w', pady=(17, 7))
        box = ttk.Frame(outer)
        box.pack(fill='both', expand=True)
        columns = ('code', 'target', 'progress', 'state', 'engine', 'message')
        self.table = ttk.Treeview(box, columns=columns, show='headings', selectmode='browse')
        for name, title, width in zip(columns, ['Mã đơn', 'Nhân vật', 'Like / yêu cầu', 'Trạng thái', 'Engine', 'Phản hồi engine'], [175, 160, 120, 150, 90, 330]):
            self.table.heading(name, text=title)
            self.table.column(name, width=width, minwidth=70, stretch=name in ('target', 'message'))
        scroll = ttk.Scrollbar(box, orient='vertical', command=self.table.yview)
        horizontal = ttk.Scrollbar(box, orient='horizontal', command=self.table.xview)
        self.table.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        scroll.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        box.rowconfigure(0, weight=1); box.columnconfigure(0, weight=1)
        self.table.tag_configure('error', foreground='#b42318')
        self.table.tag_configure('done', foreground='#067647')
        self.detail = tk.StringVar(value='Chọn một đơn để xem toàn bộ phản hồi engine.')
        ttk.Label(outer, textvariable=self.detail, wraplength=1100).pack(anchor='w', pady=8)
        self.table.bind('<<TreeviewSelect>>', self.select_job)
        self.log = scrolledtext.ScrolledText(outer, height=6, font=('Consolas', 10), state='disabled', wrap='word')
        self.log.pack(fill='x')
        ttk.Label(outer, text='Dừng/đóng receiver KHÔNG dừng đơn trong engine. Không chạy hai receiver chung state.json. Mật khẩu không lưu xuống đĩa.', wraplength=1100).pack(anchor='w', pady=(9, 0))
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.root.after(150, self.drain)

    def append_log(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', f'{datetime.now():%H:%M:%S}  {text}\n')
        if int(self.log.index('end-1c').split('.')[0]) > 500:
            self.log.delete('1.0', '100.0')
        self.log.see('end'); self.log.configure(state='disabled')

    def start(self):
        if self.worker and self.worker.is_alive(): return
        try:
            port, max_jobs = int(self.port.get()), int(self.max_jobs.get())
            if not 1 <= port <= 65535 or not 1 <= max_jobs <= 10: raise ValueError()
            if not self.email.get().strip() or not self.password.get(): raise ValueError()
        except ValueError:
            messagebox.showerror('Thiếu thông tin', 'Nhập email, mật khẩu, cổng 1–65535 và số đơn từ 1 đến 10.'); return
        backend, email, password = self.backend.get().strip(), self.email.get().strip(), self.password.get()
        self.password.set('')
        self.stop_event.clear()
        for entry in self.inputs: entry.configure(state='disabled')
        self.start_button.configure(state='disabled'); self.stop_button.configure(state='normal')
        self.web_status.set('WEB: Đang đăng nhập…')
        self.append_log('Bắt đầu receiver. Giữ nguyên nhật ký tiến độ; không tự hoàn tiền.')
        self.worker = threading.Thread(target=self.run, args=(backend, port, max_jobs, email, password), daemon=True)
        self.worker.start()

    def run(self, backend, port, max_jobs, email, password):
        try:
            with journal_lock(self.state_path):
                bridge = Bridge(backend, port, self.state_path, max_jobs)
                bridge.on_event = lambda kind, data: self.events.put((kind, data))
                bridge.emit('snapshot', jobs=[dict(job) for job in bridge.state['jobs'].values()])
                receive_loop(bridge, email, password, self.stop_event)
        except Exception as error:
            detail = str(error) if isinstance(error, (ApiError, RuntimeError, ValueError)) else f'{type(error).__name__}: không thể tiếp tục; kiểm tra journal/cấu hình.'
            self.events.put(('fatal', {'message': detail}))
        finally:
            password = ''
            self.events.put(('stopped', {}))

    def stop(self):
        self.stop_event.set()
        self.stop_button.configure(state='disabled')
        self.append_log('Đang dừng receiver sau yêu cầu hiện tại (có thể mất 20–40 giây). Engine có thể vẫn chạy.')

    def close(self):
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno('Đóng receiver?', 'Receiver sẽ dừng nhận đơn; engine có thể vẫn chạy. Giữ nguyên tiến độ và đóng?'): return
            self.closing = True; self.stop()
        else: self.root.destroy()

    def render_job(self, job):
        key = job['order_id']; self.rows[key] = job
        state = job.get('state', 'claimed')
        values = (job.get('order_code', key), job.get('target_name', ''),
                  f'{job.get("done", 0):,} / {job.get("requested", 0):,}', LABELS.get(state, state),
                  job.get('engineStatus', ''), job.get('engineMessage', ''))
        tags = ('error',) if state == 'needs_review' else (('done',) if state in ('completed', 'refunded', 'cancelled', 'deleted') else ())
        if self.table.exists(key): self.table.item(key, values=values, tags=tags)
        else: self.table.insert('', 'end', iid=key, values=values, tags=tags)
        # Bound displayed completed history; the on-disk journal is untouched.
        if len(self.rows) > 300:
            for old, data in list(self.rows.items()):
                if data.get('state') in ('completed', 'refunded', 'cancelled', 'deleted'):
                    self.table.delete(old); del self.rows[old]; break

    def select_job(self, _event=None):
        chosen = self.table.selection()
        if chosen:
            job = self.rows.get(chosen[0], {})
            self.detail.set(f'{job.get("order_code", chosen[0])}: {job.get("engineMessage") or "Chưa có phản hồi lỗi từ engine."}')

    def drain(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind in ('web', 'engine'):
                    var = self.web_status if kind == 'web' else self.engine_status
                    text = f'{kind.upper()}: {data["message"]}'
                    if var.get() != text: self.append_log(text)
                    var.set(text)
                elif kind in ('error', 'fatal'):
                    self.append_log(data['message'])
                    if data.get('order_id') in self.rows:
                        job = dict(self.rows[data['order_id']]); job['engineMessage'] = data['message']; self.render_job(job)
                    if kind == 'fatal': self.web_status.set('Receiver đã dừng do lỗi — xem nhật ký bên dưới')
                elif kind == 'job': self.render_job(data['job'])
                elif kind == 'snapshot':
                    for job in data['jobs']: self.render_job(job)
                    self.count_status.set(f'Đang theo dõi {len(data["jobs"])} đơn trên máy này · Cập nhật {datetime.now():%H:%M:%S}')
                elif kind == 'closed':
                    job = self.rows.get(data['order_id'])
                    if job:
                        job = dict(job); job['state'] = data['status']; self.render_job(job)
                        self.append_log(f'{job.get("order_code", data["order_id"])}: {LABELS.get(data["status"], data["status"])}')
                elif kind == 'stopped':
                    for entry in self.inputs: entry.configure(state='normal')
                    self.start_button.configure(state='normal'); self.stop_button.configure(state='disabled')
                    self.append_log('Receiver đã dừng. Nhật ký được giữ nguyên. Không đồng nghĩa engine đã dừng.')
                    if self.closing: self.root.destroy(); return
        except queue.Empty: pass
        self.root.after(150, self.drain)


def main():
    parser = argparse.ArgumentParser(description='ChaySK desktop receiver v8 — AutoBuffTrangCaNhan')
    parser.add_argument('--state', default=str(STATE_PATH))
    parser.add_argument('--self-test-ui', action='store_true', help='Open and close the UI without network activity')
    args = parser.parse_args()
    root = tk.Tk()
    app = Desktop(root, args.state)
    if args.self_test_ui:
        app.render_job({'order_id': 'demo', 'order_code': 'DEMO — không gửi engine', 'target_name': 'Nhân vật mẫu',
                        'done': 500, 'requested': 1000, 'state': 'needs_review', 'engineStatus': 'ERROR',
                        'engineMessage': 'Ví dụ: không tìm thấy nhân vật (kiểm thử UI, không tạo đơn).'})
        root.after(1000, root.destroy)
    root.mainloop()


if __name__ == '__main__':
    main()
