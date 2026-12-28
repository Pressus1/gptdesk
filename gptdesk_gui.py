#!/usr/bin/env python3
"""GPTdesk. Native monochrome quota dashboard for the local Codex installation."""
import math
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
import cairo
import gi
import gptdesk_profiles as profiles

# Порог авто-переключения (та же env-переменная, что в gptdesk.py):
# переключаемся, когда остаток 5-часового лимита опускается ниже этого значения.
SWITCH_LEFT = 100 - float(os.environ.get("GPTDESK_SWITCH_AT_USED", "95"))
from gptdesk_add_dialog import AddAccountDialog
gi.require_version('Gtk','4.0')
from gi.repository import Gtk, Gdk, GLib, Pango
from gptdesk_data import ORDER, list_keys, ROOT, current, snapshots


def box(vertical=False, gap=0):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,spacing=gap)


def label(text='',style='',shrink=False):
    item=Gtk.Label(label=text,xalign=0)
    if style: item.add_css_class(style)
    if shrink: item.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    return item


def icon(name,size=16):
    item=Gtk.Image.new_from_icon_name(name+'-symbolic')
    item.set_pixel_size(size)
    return item


def switching_paused():
    """Аварийный стоп: файл PAUSE_SWITCH рядом с программой запрещает переключения."""
    return (ROOT/'PAUSE_SWITCH').exists()


def button(name,tip,handler):
    item=Gtk.Button(child=icon(name,17),tooltip_text=tip,valign=Gtk.Align.CENTER)
    item.add_css_class('round')
    item.update_property([Gtk.AccessibleProperty.LABEL],[tip])
    item.connect('clicked',lambda *_:handler())
    return item


def separator(vertical=False):
    item=box()
    item.add_css_class('vline' if vertical else 'rule')
    item.set_size_request(1,1)
    return item


def texture(w,h,paint):
    # Rasterise only the small custom marks; native GTK handles all text and input.
    surface=cairo.ImageSurface(cairo.FORMAT_ARGB32,2*w,2*h)
    ctx=cairo.Context(surface)
    ctx.scale(2,2)
    paint(ctx)
    surface.flush()
    return Gdk.MemoryTexture.new(2*w,2*h,Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
        GLib.Bytes.new(bytes(surface.get_data())),surface.get_stride())


def artwork(kind,size):
    def paint(c):
        c.scale(size/40,size/40)
        c.translate(20,20)
        if kind<0:
            c.rotate(.36)
            c.set_line_cap(cairo.LINE_CAP_ROUND)
            c.set_line_width(5)
            c.set_source_rgb(1,1,1)
            for x,length in [(-12,5),(-4,12),(4,16),(12,9)]:
                c.move_to(x,-length); c.line_to(x,length); c.stroke()
            return
        c.arc(0,0,19.5,0,2*math.pi)
        c.clip()
        c.set_source_rgb(.95,.95,.95)
        c.paint()
        c.set_source_rgb(.055,.055,.055)
        c.rotate(-.64)
        c.set_line_width(1.9)
        if kind%4==0:
            for i in range(-6,7):
                x=i*3.3
                c.move_to(x,-21)
                c.curve_to(x-15,-4,x+14,4,x,21); c.stroke()
        elif kind%4==1:
            for i in range(10):
                c.arc(-7,6,2+i*3.4,0,math.tau); c.stroke()
        elif kind%4==2:
            for i in range(-7,8):
                x=i*3.5
                c.move_to(x-10,-22); c.line_to(x,0); c.line_to(x-10,22); c.stroke()
        else:
            c.set_line_width(1.55)
            for i in range(25):
                c.rotate(math.tau/25)
                c.move_to(0,1); c.curve_to(1,10,11,11,11,20); c.stroke()
    image=Gtk.Image.new_from_paintable(texture(size,size,paint))
    image.set_pixel_size(size)
    return image


def animate(widget):
    return widget.get_settings().get_property('gtk-enable-animations')


class Meter:
    """A single continuous value drives both the displayed number and the tick fill."""
    def __init__(self,title,symbol):
        self.target=self.shown=None
        self.tick_id=None
        self.view=box(True,0)
        head=box(gap=7)
        head.append(icon(symbol,15))
        head.append(label(title,'period'))
        self.spent=label('','spent',True)
        self.spent.set_hexpand(True)
        self.spent.set_xalign(1)
        head.append(self.spent)
        self.view.set_focusable(True)
        self.view.add_css_class('meter')
        self.period=title
        self.view.append(head)
        amount=box()
        self.value=label('—','value')
        self.pct=label('%','pct')
        self.pct.set_valign(Gtk.Align.END)
        amount.append(self.value);amount.append(self.pct)
        self.view.append(amount)
        self.bar=Gtk.Picture()
        self.bar.set_content_fit(Gtk.ContentFit.FILL)
        self.bar.set_can_shrink(True)
        self.bar.set_hexpand(True)
        self.bar.set_size_request(138,16)
        self.bar.set_valign(Gtk.Align.CENTER)
        self.bar.set_margin_top(5)
        self.bar.set_margin_bottom(13)
        self.view.append(self.bar)
        line=box(gap=6)
        line.append(icon('view-refresh',14))
        self.remaining=label('','duration')
        line.append(self.remaining)
        self.view.append(line)
        self.date=label('','detail')
        self.date.set_margin_top(3)
        self.view.append(self.date)
        self.paint(None)

    def paint(self,pct):
        self.shown=pct
        self.value.set_label('—' if pct is None else f'{pct:g}'.replace('.',','))
        self.pct.set_visible(pct is not None)
        def draw(c):
            c.set_line_cap(cairo.LINE_CAP_ROUND)
            c.set_line_width(2.6)
            for index in range(50):
                fill=max(0,min(1,(pct or 0)/2-index))
                v=.27+.70*fill
                c.set_source_rgb(v,v,v)
                x=2+index*4.4
                c.move_to(x,1.6); c.line_to(x,14.4); c.stroke()
        self.bar.set_paintable(texture(220,16,draw))

    def set(self,value):
        if self.target==value:
            return
        if self.tick_id:
            self.view.remove_tick_callback(self.tick_id)
            self.tick_id=None
        self.target=value
        if value is None or not animate(self.view):
            self.paint(value)
            return
        start=self.shown or 0
        since=GLib.get_monotonic_time()
        def step(widget,clock):
            t=min(1,max(0,(clock.get_frame_time()-since)/400000))
            n=round(start+(value-start)*(1-(1-t)**3))
            if t>=1:
                self.paint(value)
                self.tick_id=None
                return False
            if n!=self.shown:
                self.paint(n)
            return True
        self.tick_id=self.view.add_tick_callback(step)

    def show(self,lim,now):
        pct=None if lim.expired(now) else lim.left
        self.set(pct)
        duration,date=lim.text(now)
        if getattr(self,'last',None)==(pct,duration,date,lim.reset):
            return
        self.last=(pct,duration,date,lim.reset)
        self.remaining.set_label(duration)
        self.date.set_label(date)
        tip='Нет свежих данных' if pct is None else f'Осталось {pct:g} % · Использовано {100-pct:g} %'
        if lim.reset and not lim.expired(now):
            exact=datetime.fromtimestamp(lim.reset).astimezone().strftime('%d.%m.%Y %H:%M %Z')
            tip+='\nСброс '+('примерно ' if lim.approx else '')+exact
        self.spent.set_label('' if pct is None else f'Расход {100-pct:g}%')
        if tip!=getattr(self,'tip',None):
            self.tip=tip
            self.view.update_property([Gtk.AccessibleProperty.LABEL],[self.period+' · '+tip])


class Card:
    def __init__(self,desk,index):
        self.desk=desk
        self.idx=index
        self.view=box(True,0)
        self.view.add_css_class('tile')
        top=box(gap=12)
        top.append(artwork(index,39))
        identity=box(True,2)
        identity.set_hexpand(True)
        self.name=label('','address',True)
        identity.append(self.name)
        status=box(gap=6)
        self.tag=label('●  Текущий   ·','active-tag')
        self.stamp=label('','detail',True)
        status.append(self.tag)
        status.append(self.stamp)
        identity.append(status)
        top.append(identity)
        self.menu=Gtk.MenuButton(icon_name='view-more-symbolic',has_frame=False,valign=Gtk.Align.CENTER)
        self.menu.set_tooltip_text('Действия с аккаунтом')
        self.pop=Gtk.Popover(has_arrow=False)
        self.menu.set_popover(self.pop)
        top.append(self.menu)
        self.view.append(top)
        line=separator()
        line.set_margin_top(15);line.set_margin_bottom(16)
        self.view.append(line)
        body=box(gap=19)
        self.meters=[Meter('5 часов','preferences-system-time'),Meter('Неделя','x-office-calendar')]
        sizes=Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        for i,m in enumerate(self.meters):
            if i:body.append(separator(True))
            sizes.add_widget(m.view)
            m.view.set_hexpand(True)
            body.append(m.view)
        self.view.append(body)

    def set(self,row,active):
        self.row=row
        self.active=active
        hidden=self.desk.hidden
        name=f'Аккаунт {self.idx+1:02}' if hidden else row.email
        self.name.set_label(name)
        self.menu.update_property([Gtk.AccessibleProperty.LABEL],['Действия · '+name])
        self.name.set_tooltip_text(None if hidden else name)
        self.tag.set_visible(active)
        (self.view.add_css_class if active else self.view.remove_css_class)('active')
        buttons=box(True,3)
        def action(text,fn):
            b=Gtk.Button(label=text)
            b.connect('clicked',lambda *_:(self.pop.popdown(),fn()))
            buttons.append(b)
        if not hidden:
            action('Скопировать адрес',lambda:self.view.get_clipboard().set(row.email))
        if active:
            action('Выйти из аккаунта…',lambda:self.desk.confirm('logout',row,name))
        elif row.key in self.desk.stored:
            action('Переключиться…',lambda:self.desk.confirm('switch',row,name))
        if row.key in self.desk.profiles:
            action('Убрать из GPTdesk…',lambda:self.desk.forget(row,name))
        self.pop.set_child(buttons)
        self.update(time.time())

    def update(self,now):
        for meter,lim in zip(self.meters,self.row.limits):
            meter.show(lim,now)
        at=self.row.observed
        if not at or all(l.left is None for l in self.row.limits):
            status='Нет данных'
            if getattr(self.row,'reason',''):
                status+=' · '+self.row.reason[:48]
        else:
            dt=datetime.fromtimestamp(at)
            old=now-at>3600
            status=('Устарело · ' if old else 'Данные на ')+dt.strftime('%d.%m %H:%M' if old else '%H:%M')
            # Причина сбоя замера — чтобы «устарело» объяснялось, а не висело безимя.
            if old and getattr(self.row,'reason',''):
                status+=' · '+self.row.reason[:48]
        if getattr(self,'slim',False) and self.active:status=status.removeprefix('Данные на ')
        if self.stamp.get_label()!=status:self.stamp.set_label(status)



class SmallMeter(Meter):
    def __init__(self,title):
        self.period=title
        self.target=self.shown=self.tick_id=None
        self.view=box(gap=13)
        self.view.set_valign(Gtk.Align.CENTER)
        self.view.add_css_class('mini')
        self.view.set_hexpand(False)
        self.view.set_overflow(Gtk.Overflow.HIDDEN)
        self.amount=box(True,3)
        pair=box()
        self.value=label('—','num')
        self.pct=label('%','num')
        pair.append(self.value);pair.append(self.pct)
        self.amount.append(pair)
        self.bar=Gtk.Picture()
        self.bar.set_content_fit(Gtk.ContentFit.FILL)
        self.bar.set_can_shrink(True)
        self.bar.set_size_request(67,6)
        self.bar.set_property('can-shrink',True)
        self.bar.set_hexpand(True)
        self.bar.set_valign(Gtk.Align.CENTER)
        self.amount.append(self.bar)
        self.view.append(self.amount)
        self.when=box(True,2)
        self.remaining=label('','countdown',True)
        self.date=label('','detail',True)
        self.when.append(self.remaining);self.when.append(self.date)
        self.view.append(self.when)
        self.spent=label()
        self.paint(None)

    def resize(self,slim):
        self.view.set_size_request(110 if slim else 220,-1)
        self.when.set_size_request(128,-1)
        self.when.set_hexpand(True)
        self.amount.set_hexpand(slim)
        self.bar.set_hexpand(slim)
        self.bar.set_halign(Gtk.Align.FILL)
        self.amount.set_size_request(110 if slim else 79,-1)
        if parent:=self.remaining.get_parent():parent.remove(self.remaining)
        if slim:
            self.amount.append(self.remaining)
        else:
            self.when.prepend(self.remaining)
        self.when.set_visible(not slim)

    def show(self,lim,now):
        old=getattr(self,'last',None)
        super().show(lim,now)
        if self.last!=old:
            self.view.set_tooltip_text(self.tip)

    def paint(self,pct):
        self.shown=pct
        self.value.set_label('—' if pct is None else f'{pct:g}'.replace('.',','))
        self.pct.set_visible(pct is not None)
        def draw(c):
            for i in range(25):
                shade=.26+.7*max(0,min(1,(pct or 0)/4-i))
                c.set_source_rgb(shade,shade,shade)
                c.rectangle(i*4,0,2.7,7)
                c.fill()
        self.bar.set_paintable(texture(100,7,draw))


def table_header(slim):
    row=box(gap=14)
    row.add_css_class('table-head')
    for i,title in enumerate(('Аккаунт','5 часов','Неделя','')):
        text=label(title)
        if i==0:text.set_hexpand(True)
        elif i==3:text.set_size_request(36,-1)
        else:text.set_size_request(110 if slim else 227,-1)
        row.append(text)
    return row


class Compact(Card):
    def __init__(self,desk,index):
        self.desk=desk
        self.idx=index
        self.view=box(gap=14)
        self.view.add_css_class('compact-row')
        self.identity=box(gap=10)
        self.identity.set_hexpand(True)
        self.identity.set_valign(Gtk.Align.CENTER)
        self.avatar=artwork(index,30)
        self.identity.append(self.avatar)
        meta=box(True,1)
        self.name=label('','address',True)
        meta.append(self.name)
        status=box(gap=4)
        self.tag=label('●  Текущий   ·','active-tag')
        self.stamp=label('','detail',True)
        status.append(self.tag)
        status.append(self.stamp)
        meta.append(status)
        self.identity.append(meta)
        self.view.append(self.identity)
        self.meters=[SmallMeter('5 часов'),SmallMeter('Неделя')]
        for m in self.meters:self.view.append(m.view)
        self.menu=Gtk.MenuButton(icon_name='view-more-symbolic',has_frame=False,valign=Gtk.Align.CENTER)
        self.menu.set_size_request(36,-1)
        self.menu.set_tooltip_text('Действия с аккаунтом')
        self.pop=Gtk.Popover(has_arrow=False)
        self.menu.set_popover(self.pop)
        self.view.append(self.menu)
        self.slim=None

    def resize(self,slim):
        if self.slim==slim:return
        self.slim=slim
        self.avatar.set_visible(not slim)
        self.tag.set_label('● Сейчас' if slim else '●  Текущий   ·')
        for m in self.meters:m.resize(slim)
        if hasattr(self,"row"):self.update(time.time())


class Desk:
    def __init__(self,app):
        self.window=Gtk.ApplicationWindow(application=app,title='GPTdesk',default_width=1000,default_height=814)
        self.window.add_css_class('desk')
        if not animate(self.window):self.window.add_css_class('no-motion')
        self.cards={}
        self.columns=0
        self.hidden=False
        self.busy=False
        self.closed=False
        self.compact=None
        self.key=self.live=None
        self.stored=snapshots()
        self.profiles=profiles.load()
        self.add_cancel=None
        self.syncing=False
        self.all_running=False
        self.all_proc=None
        self.all_started=0
        self.auto=False
        self.auto_at=0
        self.sync_note=False
        self.next_auto=0
        self.next_profiles=0
        self.interval=300
        self.next_read=0
        self.next_file=0
        self.previous_stamp=self.file_stamp()
        self.expired=set()
        self.window.connect('close-request',self.close)
        header=Gtk.HeaderBar()
        header.set_title_widget(box())
        brand=box(gap=8)
        brand.append(artwork(-1,23)); brand.append(label('GPTdesk','brand'))
        header.pack_start(brand)
        self.window.set_titlebar(header)
        outer=box(True)
        self.window.set_child(outer)
        top=box(gap=10)
        top.set_margin_start(26);top.set_margin_end(26)
        top.set_margin_top(20);top.set_margin_bottom(20)
        intro=box(True,2)
        intro.set_hexpand(True)
        intro.append(label('Лимиты Codex','heading'))
        self.summary=label('','sub',True)
        intro.append(self.summary)
        top.append(intro)
        self.eye=button('view-conceal','Скрыть почту',self.toggle)
        top.append(self.eye)
        self.add=Gtk.Button(valign=Gtk.Align.CENTER,tooltip_text='Добавить аккаунт')
        self.add.add_css_class('add-account')
        self.add.update_property([Gtk.AccessibleProperty.LABEL],['Добавить аккаунт'])
        add_content=box(gap=7)
        add_content.append(icon('list-add',16))
        self.add_label=label('Добавить аккаунт')
        add_content.append(self.add_label)
        self.add.set_child(add_content)
        top.append(self.add)
        self.reload=Gtk.Button(valign=Gtk.Align.CENTER)
        self.reload.add_css_class('refresh')
        self.reload.set_tooltip_text('Обновить Codex и подключённые профили, перечитать остальные данные (Ctrl+R)')
        refresh_body=box(gap=8)
        self.spinner=Gtk.Spinner()
        self.sync_icon=icon('view-refresh')
        refresh_body.append(self.spinner); refresh_body.append(self.sync_icon)
        refresh_body.append(label('Обновить'))
        self.reload.set_child(refresh_body)
        self.reload.connect('clicked',lambda *_:self.refresh(manual=True))
        top.append(self.reload)
        outer.append(top)
        self.make_toolbar(outer)
        self.notice=label('','notice')
        self.notice.set_wrap(True)
        self.notice.set_margin_start(25);self.notice.set_margin_end(25);self.notice.set_margin_bottom(6)
        self.notice.set_visible(False)
        outer.append(self.notice)
        self.scroll=Gtk.ScrolledWindow(vexpand=True,hexpand=True)
        self.scroll.set_policy(Gtk.PolicyType.EXTERNAL,Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_min_content_width(465)
        self.scroll.set_min_content_height(288)
        self.grid=Gtk.Grid(column_homogeneous=True,row_homogeneous=True,column_spacing=15,row_spacing=15)
        self.grid.set_margin_start(25);self.grid.set_margin_end(25)
        self.grid.set_margin_top(1);self.grid.set_margin_bottom(3)
        self.grid.set_valign(Gtk.Align.START)
        self.scroll.set_child(self.grid)
        self.pin=Gtk.Frame(valign=Gtk.Align.START)
        self.pin.add_css_class('pinned')
        self.pin.set_visible(False)
        self.pin.set_margin_start(25)
        self.pin.set_margin_end(25)
        outer.append(self.pin)
        self.scroll.get_vadjustment().connect('value-changed',self.update_pin)
        outer.append(self.scroll)
        footer=box(gap=8)
        footer.set_margin_start(26);footer.set_margin_end(19)
        footer.set_margin_top(8);footer.set_margin_bottom(10)
        footer.append(icon('preferences-system-time',14))
        self.info=label('Местное время','foot',True)
        self.info.set_hexpand(True)
        footer.append(self.info)
        self.more=Gtk.MenuButton(has_frame=False)
        self.options=Gtk.Popover(has_arrow=False)
        self.more.set_popover(self.options)
        options=box(True,gap=2)
        for seconds,text in [(60,'Каждую минуту'),(300,'Каждые 5 минут'),(900,'Каждые 15 минут'),(0,'Вручную')]:
            b=Gtk.Button(label=text)
            b.connect('clicked',lambda _,n=seconds:self.set_interval(n))
            options.append(b)
        options.append(separator())
        old=Gtk.Button(label='Прежнее окно…')
        old.connect('clicked',self.legacy)
        options.append(old)
        self.options.set_child(options)
        self.set_interval(300)
        footer.append(self.more)
        outer.append(footer)
        self.add_dialog=AddAccountDialog(self.window,self.add,self.add_account)
        self.add.connect('clicked',self.add_dialog.show)
        ctrl=Gtk.EventControllerKey()
        ctrl.connect('key-pressed',self.keypress)
        self.window.add_controller(ctrl)
        self.render()
        self.window.present()
        self.refresh()
        self.scroll.get_hadjustment().connect('changed',self.resize)
        GLib.timeout_add_seconds(1,self.timer)

    def close(self,*_):
        self.add_dialog.close()
        self.closed=True
        if self.add_cancel:self.add_cancel.set()
        return False

    def legacy(self,*_):
        self.options.popdown()
        subprocess.Popen([sys.executable,str(ROOT/'gptdesk_classic.py')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def keypress(self,ctrl,key,code,mods):
        if self.add_dialog.opened:
            return self.add_dialog.keypress(key)
        if key in (Gdk.KEY_F,Gdk.KEY_f) and mods&Gdk.ModifierType.CONTROL_MASK:
            self.search.grab_focus()
            return True
        if key==Gdk.KEY_F5 or (mods&Gdk.ModifierType.CONTROL_MASK and key in (Gdk.KEY_r,Gdk.KEY_R)):
            self.refresh(manual=True)
            return True
        return False

    def set_interval(self,n):
        self.interval=n
        self.next_read=time.monotonic()+n
        self.more.set_label(f'Все · раз в {n//60} мин' if n else 'Обновлять вручную')
        self.info.set_label(datetime.now().astimezone().tzname()+('  ·  Все аккаунты раз в 5 мин' if self.compact else '   ·   Все аккаунты раз в 5 мин'))
        self.options.popdown()

    def toggle(self):
        self.hidden=not self.hidden
        self.search.set_text('')
        self.search.set_property('placeholder-text','Номер аккаунта' if self.hidden else 'Поиск по почте')
        self.grid_state=None
        self.eye.set_child(icon('view-reveal' if self.hidden else 'view-conceal',17))
        tip='Показать почту' if self.hidden else 'Скрыть почту'
        self.eye.set_tooltip_text(tip)
        self.eye.update_property([Gtk.AccessibleProperty.LABEL],[tip])
        self.render()

    def message(self,msg):
        self.notice.set_label(msg)
        self.notice.set_visible(bool(msg))

    def make_toolbar(self,outer):
        self.mode=None
        self.table=False
        self.sort=0
        self.visible_keys=[]
        self.grid_state=None
        self.rows={}
        self.sticky=None
        self.table_head=None
        self.narrow=False
        self.small=False
        bar=box(gap=10)
        bar.set_margin_start(25)
        bar.set_margin_end(25)
        bar.set_margin_bottom(14)
        self.search=Gtk.SearchEntry(hexpand=True)
        self.search.set_property('placeholder-text','Поиск по почте')
        self.search.set_property('width-chars',6)
        self.search.set_tooltip_text('Найти аккаунт  ·  Ctrl+F')
        self.search.connect('search-changed',lambda *_:self.apply_filter())
        self.search.connect('stop-search',lambda w:w.set_text(''))
        bar.append(self.search)
        self.order=Gtk.MenuButton(has_frame=False)
        self.order.add_css_class('order')
        sortbox=box(gap=7)
        sortbox.append(icon('view-sort-ascending',16))
        self.order_label=label(ORDER[0])
        sortbox.append(self.order_label)
        sortbox.append(icon('pan-down',13))
        self.order.set_child(sortbox)
        self.order.set_tooltip_text('Сортировка')
        self.order.update_property([Gtk.AccessibleProperty.LABEL],['Сортировка'])
        popup=Gtk.Popover(has_arrow=False)
        choices=box(True,1)
        for i,title in enumerate(ORDER):
            if i in (1,3,5,7):choices.append(separator())
            b=Gtk.Button()
            b.set_child(label(title))
            b.connect('clicked',lambda _,n=i:self.set_order(n))
            choices.append(b)
        popup.set_child(choices)
        self.order.set_popover(popup)
        bar.append(self.order)
        switch=box(gap=2)
        switch.add_css_class('modes')
        self.views=[]
        for i,(name,tip) in enumerate([('view-grid','Карточки'),('view-list','Таблица')]):
            btn=Gtk.ToggleButton(child=icon(name,17),tooltip_text=tip)
            btn.update_property([Gtk.AccessibleProperty.LABEL],[tip])
            btn.connect('clicked',lambda _,m=i:self.choose_mode(bool(m)))
            self.views.append(btn)
            switch.append(btn)
        bar.append(switch)
        outer.append(bar)
        self.head=box(True)
        self.head.set_margin_start(25)
        self.head.set_margin_end(25)
        outer.append(self.head)
        self.empty=label('Нет совпадений. Попробуйте другой запрос.','no-results')
        self.empty.set_visible(False)
        outer.append(self.empty)

    def set_order(self,idx):
        self.sort=idx
        self.order_label.set_label(ORDER[idx])
        self.order.set_tooltip_text('Сортировка · '+ORDER[idx])
        self.order.popdown()
        self.apply_filter()

    def choose_mode(self,table):
        self.mode=table
        self.render()
        self.scroll.get_vadjustment().set_value(0)

    def apply_filter(self):
        if not hasattr(self,'scroll'):return
        self.scroll.get_vadjustment().set_value(0)
        self.arrange()

    def arrange(self):
        if not hasattr(self,'scroll'):return
        query=self.search.get_text()
        keys=list_keys(self.rows,self.key,query,self.sort,time.time(),self.hidden)
        self.visible_keys=keys
        total=len(self.rows)
        state=(tuple(keys),self.key,self.columns,self.table,self.narrow,total,bool(query.strip()))
        if self.grid_state==state:return
        caption=f'Аккаунтов {total}' if self.narrow else f'Аккаунтов {total}   ·   Остаток и время до сброса'
        self.summary.set_label(f'Найдено {len(keys)} из {total}' if query.strip() else caption)
        self.empty.set_visible(bool(query and not keys))
        self.grid_state=state
        self.pin.set_child(None)
        while child:=self.head.get_first_child():self.head.remove(child)
        while child:=self.grid.get_first_child():self.grid.remove(child)
        self.grid.set_row_spacing(0 if self.table else 15)
        self.grid.set_column_spacing(0 if self.table else 15)
        self.sticky=None
        if self.table and keys:
            self.head.append(table_header(self.narrow))
        self.head.set_visible(bool(self.table and keys))
        for i,key in enumerate(keys):
            card=self.cards[key]
            if self.table:
                card.resize(self.narrow)
                if key==self.key:
                    self.head.append(card.view)
                    continue
            index=i-int(self.table and self.key in keys)
            self.grid.attach(card.view,index%self.columns,index//self.columns,1,1)
        if not self.table and self.key in keys and len(keys)>self.columns:
            self.sticky=Compact(self, self.cards[self.key].idx)
            self.sticky.resize(self.narrow)
            self.sticky.set(self.rows[self.key],True)
        self.update_pin()

    def update_pin(self,*_):
        if not self.sticky or not self.sticky.view.get_visible():
            self.pin.set_visible(False)
            return
        show=self.scroll.get_vadjustment().get_value()>=260
        if show and self.pin.get_child()!=self.sticky.view:
            self.pin.set_child(self.sticky.view)
        self.pin.set_visible(show)

    def render(self):
        rows=self.stored.copy()
        for key,row in self.profiles.items():
            if key not in rows or row.observed>rows[key].observed:
                rows[key]=row
        # Все карточки берут цифры из одного снимка (limits.json), поэтому данные синхронны.
        # Живой ответ Codex используется только как запасной вариант, если снимка ещё нет.
        if self.live and self.live.key not in rows:
            rows[self.live.key]=self.live
        self.rows=rows
        table=len(rows)>=10 if self.mode is None else self.mode
        if tuple(rows)!=tuple(self.cards) or self.table!=table:
            self.table=table
            self.grid_state=None
            kind=Compact if table else Card
            self.cards={key:kind(self,i) for i,key in enumerate(rows)}
        for i,b in enumerate(self.views):
            b.set_active(bool(i)==table)
        for key,row in rows.items():
            self.cards[key].set(row,key==self.key)
        if self.sticky and self.key in rows and self.sticky.row.key==self.key:
            self.sticky.set(rows[self.key],True)
        self.layout()

    def resize(self,*_):
        if not getattr(self,'resizing',False):
            self.resizing=True
            GLib.idle_add(self.reflow)

    def reflow(self):
        self.resizing=False
        self.layout()
        return False

    def layout(self):
        if self.closed:return False
        width=self.window.get_width()
        cols=2 if width>=920 or not width else 1
        compact=bool(width and width<640)
        if compact!=self.compact:
            self.compact=compact
            self.add_label.set_visible(not compact)
            self.order_label.set_visible(not compact)
            zone=datetime.now().astimezone().tzname()
            self.info.set_label(zone+('  ·  Все аккаунты раз в 5 мин' if compact else '   ·   Все аккаунты раз в 5 мин'))
        self.narrow=bool(width and width<835)
        self.columns=1 if self.table else cols
        self.arrange()
        return True

    def file_stamp(self):
        try:return (ROOT/'limits.json').stat().st_mtime_ns
        except OSError:return 0

    def timer(self):
        if self.closed:return False
        now=time.time()
        clock=time.monotonic()
        # Страховка: переключение не должно залипнуть, иначе данные перестают обновляться.
        if self.auto and self.auto_at and clock-self.auto_at>420:
            self.auto=False
            self.auto_at=0
            if self.busy:self.working(False)
        # Страховка: фоновый проход не должен залипнуть навсегда (иначе таймер
        # перестаёт запускать обновления и данные «замирают»).
        if self.all_running and self.all_started and clock-self.all_started>1200:
            # Сначала реально гасим зависший процесс, иначе новый проход пойдёт
            # поверх живого старого и данные на экране разъедутся.
            self.stop_refresh()
            self.all_running=False
            self.all_proc=None
            self.all_started=0
            self.next_read=clock+60
            if not self.busy:self.all_spinner(False)
        if clock>=self.next_file:
            self.next_file=clock+5
            stamp=self.file_stamp()
            if stamp and stamp!=self.previous_stamp:
                data=snapshots()
                if data:
                    self.stored=data
                    self.previous_stamp=stamp
                    self.render()
        due=self.interval and clock>=self.next_read
        for card in self.cards.values():
            card.update(now)
            if card.active and self.interval:
                for lim in card.row.limits:
                    if lim.expired(now) and lim.reset not in self.expired:
                        self.expired.add(lim.reset)
                        due=True
        if self.sticky and self.pin.get_visible():self.sticky.update(now)
        if self.sort not in (0,7):self.arrange()
        # Единый синхронный цикл: все аккаунты (включая текущий) обновляются одним проходом.
        if due and not self.busy and not self.all_running and not self.auto and not self.add_cancel:
            self.refresh_all()
        # Авто-переключение: когда остаток 5-часового лимита опускается ниже порога — следующий годный.
        # Аварийный стоп: файл PAUSE_SWITCH в каталоге программы запрещает любые переключения.
        if (not self.busy and not self.auto and not self.all_running and not self.add_cancel
                and self.key and clock>=self.next_auto and not switching_paused()):
            row=self.rows.get(self.key)
            if row and (row.limits[0].expired(now) or (row.limits[0].left is not None and row.limits[0].left<=SWITCH_LEFT)):
                if self.has_candidate(now):self.auto_next()
        if clock>=self.next_profiles and not self.add_cancel:self.sync_profiles()
        return True

    def has_candidate(self,now):
        """Есть ли аккаунт с запасом 5-часового лимита (выше порога) — куда переключаться."""
        for key,row in self.rows.items():
            if key==self.key:continue
            five=row.limits[0]
            if five.left is None or five.expired(now):continue
            if five.left>SWITCH_LEFT:return True
        return False

    def refresh_all(self):
        """Один проход по всем аккаунтам: текущий и остальные обновляются одновременно."""
        if self.all_running:return
        self.all_running=True
        self.all_started=time.monotonic()
        self.next_read=time.monotonic()+300
        # Не блокируем интерфейс: синхронизация идёт фоном, кнопки остаются доступны.
        self.all_spinner(True)
        def worker():
            proc=None
            try:
                proc=subprocess.Popen(['bash',str(ROOT/'refresh.sh')],stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,start_new_session=True)
                self.all_proc=proc
                proc.wait(timeout=900)
            except (OSError,subprocess.TimeoutExpired):
                if proc:
                    try:proc.terminate()
                    except OSError:pass
            finally:
                self.all_proc=None
            # ВАЖНО: all_running снимается только в финальном колбэке (all_active),
            # иначе между снятием флага и завершением current() таймер успевал
            # запустить второй проход поверх живого.
            key,live=None,None
            try:key,live=current()
            except Exception:pass
            GLib.idle_add(self.all_active,key,live)
        threading.Thread(target=worker,daemon=True).start()

    def stop_refresh(self):
        """Прервать фоновый проход лимитов (перед переключением аккаунта)."""
        proc=getattr(self,'all_proc',None)
        if not proc or proc.poll() is not None:return
        try:os.killpg(os.getpgid(proc.pid),15)
        except (OSError,ProcessLookupError):
            try:proc.terminate()
            except OSError:pass
        # Если SIGTERM не подействовал — добиваем SIGKILL, чтобы старый проход
        # не жил параллельно с новым и не перетирал данные.
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:os.killpg(os.getpgid(proc.pid),9)
            except (OSError,ProcessLookupError):
                try:proc.kill()
                except OSError:pass
            try:proc.wait(timeout=2)
            except subprocess.TimeoutExpired:pass
        except OSError:
            pass

    def all_spinner(self,yes):
        if self.closed:return
        self.spinner.set_visible(yes and animate(self.window))
        self.spinner.set_spinning(yes and animate(self.window))
        self.sync_icon.set_visible(not yes or not animate(self.window))

    def all_active(self,key,live):
        """Финал прохода: снимаем флаг, уточняем текущий аккаунт, перерисовываем.
        Единственная точка завершения — иначе таймер успевал стартовать второй
        проход поверх живого (флаг снимался раньше, чем заканчивался current())."""
        if self.closed:return False
        self.all_running=False
        self.all_started=0
        self.next_read=time.monotonic()+(self.interval or 300)
        if key:self.key=key
        if live:self.live=live
        data=snapshots()
        if data:
            self.stored=data
            self.previous_stamp=self.file_stamp()
            self.render()
        if not self.busy:self.all_spinner(False)
        if self.sync_note:
            self.sync_note=False
            self.message('Данные обновлены.')
        return False

    def auto_next(self):
        self.auto=True
        self.auto_at=time.monotonic()
        self.working(True)
        self.message(f'5-часовой лимит на пороге ({SWITCH_LEFT:g}% остаток) · переключаем на следующий годный')
        def run():
            try:
                code=subprocess.run([sys.executable,str(ROOT/'gptdesk.py'),'next'],
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                    timeout=300).returncode
            except (OSError,subprocess.TimeoutExpired):code=1
            GLib.idle_add(self.auto_done,code)
        threading.Thread(target=run,daemon=True).start()

    def auto_done(self,code):
        self.auto=False
        self.working(False)
        # Повтор не раньше чем через 10 минут: иначе каждый тик дёргает next заново.
        self.next_auto=time.monotonic()+600
        if code:self.message('Авто-переключение не завершено. Проверьте вход в ChatGPT.')
        else:self.message('Переключено автоматически на следующий годный аккаунт.')
        self.refresh_all()
        return False

    def working(self,yes):
        self.busy=yes
        self.reload.set_sensitive(not yes and not self.add_cancel)
        self.add.set_sensitive(not yes and not self.add_cancel and not self.syncing)
        if yes:
            self.spinner.set_visible(animate(self.window))
            self.spinner.set_spinning(animate(self.window))
            self.sync_icon.set_visible(not animate(self.window))
        elif self.all_running:
            self.all_spinner(True)
        else:
            self.all_spinner(False)

    def refresh(self,manual=False):
        if self.busy or self.closed or self.add_cancel:return
        if manual or time.monotonic()>=self.next_profiles:self.sync_profiles()
        if manual and not self.all_running:
            self.sync_note=True
            self.message('Обновляем лимиты всех аккаунтов…')
            self.refresh_all()
        if not manual:
            self.working(True)
        if not manual:self.message('' if self.cards else 'Загружаем лимиты…')
        data=snapshots()
        if data:
            self.stored=data
            self.render()
        def worker():
            # Только определяем текущий аккаунт; цифры берём из общего снимка,
            # чтобы все карточки показывали один момент времени.
            try:
                key,_=current()
                error=''
            except PermissionError:
                key,error=None,'Войдите в Codex. Показаны сохранённые данные.'
            except Exception:
                key,error=None,'Не удалось связаться с Codex. Проверьте подключение и повторите обновление.'
            GLib.idle_add(self.finish,key,error)
        threading.Thread(target=worker,daemon=True).start()

    def finish(self,key,error):
        if self.closed:return
        self.key=key
        if self.busy:self.working(False)
        self.next_read=time.monotonic()+self.interval
        self.render()
        if error:self.message(error)
        elif not self.all_running and not self.sync_note:self.message('')
        self.info.set_tooltip_text('Все аккаунты обновляются одним проходом. Знак ≈ означает примерное время.')
        return False

    def sync_profiles(self):
        if self.syncing:return
        self.next_profiles=time.monotonic()+1800
        if not self.profiles:return
        self.syncing=True
        self.add.set_sensitive(False)
        rows=list(self.profiles.values())
        def worker():
            failed=0
            for row in rows:
                if self.closed:return
                try:profiles.update(row)
                except Exception:failed+=1
            GLib.idle_add(self.synced,failed)
        threading.Thread(target=worker,daemon=True).start()

    def synced(self,failed):
        if self.closed:return
        self.syncing=False
        self.add.set_sensitive(not self.busy)
        self.profiles=profiles.load()
        self.render()
        if failed:self.message('Часть профилей не обновилась. На карточках указано время последней проверки.')

    def add_account(self,data,*_):
        if self.add_cancel or self.busy or self.syncing:return
        parts=[p.strip() for p in (data or '').split('|')]
        if len(parts)<2 or '@' not in parts[0]:
            self.message('Введите данные в формате: login | password | 2fa token')
            return
        email,password=parts[0],parts[1]
        secret=parts[2] if len(parts)>2 else ''
        path=ROOT/'accounts.tsv'
        try:lines=path.read_text().splitlines()
        except OSError:lines=[]
        if any(l.split('\t')[0].strip()==email for l in lines if l.strip()):
            self.message('Этот аккаунт уже есть в списке. Повторно добавлять его не нужно.')
            return
        try:
            # Пароли и TOTP-секреты: файл только для владельца.
            os.makedirs(path.parent,exist_ok=True)
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
            with os.fdopen(fd,'a') as f:
                f.write(f'{email}\t{password}\t{secret}\n')
            os.chmod(path,0o600)
        except OSError as e:
            self.message(f'Не удалось записать accounts.tsv: {e.strerror}')
            return
        self.message('Аккаунт добавлен. Обновляем лимиты…')
        if not self.all_running:self.refresh_all()

    def forget(self,row,name):
        if self.syncing:
            self.message('Дождитесь обновления профилей.')
            return
        dlg=Gtk.MessageDialog(transient_for=self.window,modal=True,text='Убрать профиль из GPTdesk?',
            secondary_text=name+'\nБудут удалены только локальные данные этого подключения. Ваш аккаунт ChatGPT сохранится.')
        dlg.add_button('Отмена',Gtk.ResponseType.CANCEL)
        dlg.add_button('Убрать',Gtk.ResponseType.OK)
        def answer(dialog,response):
            dialog.destroy()
            if response!=Gtk.ResponseType.OK:return
            if self.syncing:
                self.message('Дождитесь обновления профилей.')
                return
            try:profiles.remove(row.key)
            except (OSError,ValueError):
                self.message('Не удалось удалить локальные данные профиля.')
                return
            self.profiles.pop(row.key,None)
            self.render()
            self.message('Профиль отключён от GPTdesk.')
        dlg.connect('response',answer)
        dlg.present()

    def confirm(self,cmd,row,name):
        # Фоновый проход лимитов (all_running) переключению не мешает:
        # блокируем только собственную операцию выхода/переключения.
        if self.busy or self.add_cancel:
            self.message('Дождитесь завершения обновления.')
            return
        title='Выйти из аккаунта?' if cmd=='logout' else 'Переключить аккаунт?'
        dlg=Gtk.MessageDialog(transient_for=self.window,modal=True,text=title,
                secondary_text=name+'\nТекущий сеанс ChatGPT может прерваться.')
        dlg.add_button('Отмена',Gtk.ResponseType.CANCEL)
        dlg.add_button('Выйти' if cmd=='logout' else 'Переключить',Gtk.ResponseType.OK)
        dlg.set_default_response(Gtk.ResponseType.CANCEL)
        def answer(dialog,response):
            dialog.destroy()
            if response!=Gtk.ResponseType.OK or self.busy:return
            # Переключение важнее фонового замера: гасим его, чтобы не делили Chrome/лок.
            self.stop_refresh()
            self.working(True)
            self.message('Выполняется выход…' if cmd=='logout' else 'Переключаем аккаунт…')
            args=[sys.executable,str(ROOT/'gptdesk.py'),cmd]
            if cmd=='switch':args.append(row.email)
            def run():
                try:
                    code=subprocess.run(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=240).returncode
                except (OSError,subprocess.TimeoutExpired):code=1
                GLib.idle_add(self.completed,code)
            threading.Thread(target=run,daemon=True).start()
        dlg.connect('response',answer)
        dlg.present()

    def completed(self,code):
        if self.closed:return
        self.working(False)
        if code:self.message('Команда не завершена. Проверьте вход в ChatGPT.')
        else:self.refresh()


def main():
    app=Gtk.Application(application_id='local.gptdesk.Limits')
    def start(app):
        if app.get_active_window():
            app.get_active_window().present()
            return
        GLib.set_application_name('GPTdesk')
        provider=Gtk.CssProvider()
        provider.load_from_path(str(ROOT/'gptdesk.css'))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(),provider,Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.Settings.get_default().set_property('gtk-application-prefer-dark-theme',True)
        app.desk=Desk(app)
    app.connect('activate',start)
    app.run(None)


if __name__=='__main__':
    main()
