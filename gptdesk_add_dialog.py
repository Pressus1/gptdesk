"""Presentation-only name field. No input is passed to the existing sign-in flow."""
from pathlib import Path
import gi

gi.require_version('Gtk','4.0')
gi.require_version('Gdk','4.0')
from gi.repository import Gdk, Gtk, GLib


class AddAccountDialog:
    def __init__(self, window, opener, on_login):
        self.window = window
        self.opener = opener
        self.on_login = on_login
        self.opened = False
        self.content = window.get_child()
        window.set_child(None)
        overlay = Gtk.Overlay(child=self.content)
        window.set_child(overlay)
        self.style = Gtk.CssProvider()
        self.style.load_from_path(str(Path(__file__).with_suffix('.css')))
        Gtk.StyleContext.add_provider_for_display(window.get_display(), self.style,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION+1)
        self.layer = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.CROSSFADE,
                                  halign=Gtk.Align.FILL, valign=Gtk.Align.FILL)
        self.layer.set_can_target(False)
        overlay.add_overlay(self.layer)
        backdrop = Gtk.Overlay()
        backdrop.add_css_class('add-backdrop')
        self.layer.set_child(backdrop)
        background = Gtk.Box(hexpand=True,vexpand=True)
        backdrop.set_child(background)
        outside = Gtk.GestureClick()
        outside.connect('released',lambda *_: self.close())
        background.add_controller(outside)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,halign=Gtk.Align.CENTER,
                        valign=Gtk.Align.CENTER,accessible_role=Gtk.AccessibleRole.DIALOG)
        panel.add_css_class('add-sheet')
        panel.update_property([Gtk.AccessibleProperty.LABEL],['Добавить аккаунт'])
        backdrop.add_overlay(panel)
        titlebar = Gtk.Box(spacing=12)
        titlebar.add_css_class('add-top')
        panel.append(titlebar)
        glyph = Gtk.Image.new_from_icon_name('avatar-default-symbolic')
        glyph.set_pixel_size(21)
        glyph.add_css_class('add-avatar')
        titlebar.append(glyph)
        title = Gtk.Label(label='Добавить аккаунт',xalign=0,hexpand=True)
        title.add_css_class('add-title')
        titlebar.append(title)
        self.cross = Gtk.Button(icon_name='window-close-symbolic', tooltip_text='Закрыть  ·  Esc')
        self.cross.add_css_class('add-cross')
        self.cross.update_property([Gtk.AccessibleProperty.LABEL],['Закрыть'])
        self.cross.connect('clicked',lambda *_:self.close())
        titlebar.append(self.cross)

        name = Gtk.Label(label='Введите данные',xalign=0)
        name.add_css_class('add-caption')
        panel.append(name)
        self.entry = Gtk.Entry(placeholder_text='login | password | 2fa token', max_length=256,
                               input_hints=Gtk.InputHints.PRIVATE | Gtk.InputHints.NO_SPELLCHECK)
        self.entry.set_enable_undo(False)
        self.entry.set_activates_default(False)
        self.entry.set_icon_from_icon_name(Gtk.EntryIconPosition.PRIMARY,'document-edit-symbolic')
        self.entry.update_property([Gtk.AccessibleProperty.LABEL],['Введите данные · login | password | 2fa token'])
        self.entry.add_css_class('add-field')
        name.set_mnemonic_widget(self.entry)
        panel.append(self.entry)
        footer = Gtk.Box(spacing=12,halign=Gtk.Align.END)
        footer.add_css_class('add-actions')
        self.dismiss = Gtk.Button(label='Закрыть')
        self.dismiss.add_css_class('add-dismiss')
        self.dismiss.connect('clicked',lambda *_:self.close())
        footer.append(self.dismiss)
        self.login = Gtk.Button()
        self.login.add_css_class('add-login')
        line = Gtk.Box(spacing=9)
        line.append(Gtk.Label(label='Войти через ChatGPT'))
        line.append(Gtk.Image.new_from_icon_name('go-next-symbolic'))
        self.login.set_child(line)
        self.login.set_tooltip_text('Открыть обычный вход без передачи названия')
        self.login.connect('clicked',self._login)
        footer.append(self.login)
        panel.append(footer)
        self.layer.connect('notify::child-revealed', self._focus)

    def _focus(self,*_):
        if self.opened:
            self.entry.grab_focus()

    def show(self,*_):
        if self.opened:
            self._focus()
            return
        self.opened = True
        self.layer.set_transition_duration(145 if self.window.get_settings().get_property('gtk-enable-animations') else 0)
        self.content.set_sensitive(False)
        self.layer.set_can_target(True)
        self.layer.set_reveal_child(True)
        GLib.idle_add(self._focus)

    def close(self):
        if not self.opened:return
        self.opened = False
        self.entry.set_text('')
        self.layer.set_can_target(False)
        self.layer.set_reveal_child(False)
        self.content.set_sensitive(True)
        self.opener.grab_focus()

    def _login(self,*_):
        if not self.opened:return
        data=self.entry.get_text()
        self.close()
        self.on_login(data)

    def keypress(self,key):
        if key == Gdk.KEY_Escape:
            self.close()
            return True
        return False
