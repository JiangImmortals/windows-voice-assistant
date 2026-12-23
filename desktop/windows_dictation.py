"""Explicitly selected Windows edit controls and a global dictation hotkey."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import struct
import time

import win32api
import win32gui
import win32process

HOTKEY = 'Ctrl+Alt+Space'
USER = ctypes.windll.user32
WM_HOTKEY = 0x0312


class EditTarget:
    def __init__(self, automation):
        self.uia = automation
        self.window = win32gui.GetForegroundWindow()
        self.title = win32gui.GetWindowText(self.window)
        self.name = 'Windows 文本框'
        self.changed = False
        self.writable = False
        self.element = None
        try:
            _, pid = win32process.GetWindowThreadProcessId(self.window)
            with win32api.OpenProcess(0x1000, False, pid) as process:
                self.name = Path(win32process.QueryFullProcessImageName(process, 0)).name
        except Exception:
            pass
        try:
            self.element = automation.element.FocusedElement
            self.pattern(self.element)
            self.writable = True
        except Exception:
            pass

    def pattern(self, element):
        props = element.Current
        if props.IsPassword or not props.IsEnabled or not props.HasKeyboardFocus:
            raise ValueError('当前控件不可写或是密码框。')
        if props.ControlType != self.uia.edit:
            raise ValueError('焦点不在可验证的文本框。')
        pattern = element.GetCurrentPattern(self.uia.value.Pattern)
        if pattern.Current.IsReadOnly:
            raise ValueError('当前文本框为只读。')
        return pattern

    def same(self, element=None):
        if self.changed or self.element is None:
            return False
        try:
            foreground = win32gui.GetForegroundWindow()
            return (foreground == self.window and win32gui.GetWindowText(foreground) == self.title
                    and self.element.Equals(element if element is not None else self.uia.element.FocusedElement))
        except Exception:
            return False

    def focus_changed(self, sender, _event):
        if not self.same(sender):
            self.changed = True

    def replacement(self, old, text):
        if not old:
            return text
        # Preserve existing draft text and honor the caret only when the provider exposes a consistent range.
        pattern = self.element.GetCurrentPattern(self.uia.text.Pattern)
        selection = pattern.GetSelection()
        if len(selection) != 1:
            raise ValueError('无法确认光标位置，请手动粘贴保留的转写。')
        selected = selection[0]
        whole = pattern.DocumentRange
        left, right = whole.Clone(), whole.Clone()
        left.MoveEndpointByRange(self.uia.endpoint.End, selected, self.uia.endpoint.Start)
        right.MoveEndpointByRange(self.uia.endpoint.Start, selected, self.uia.endpoint.End)
        prefix, suffix = left.GetText(-1), right.GetText(-1)
        if prefix + selected.GetText(-1) + suffix != old:
            raise ValueError('无法确认现有文字和光标位置。')
        return prefix + text + suffix

    def deliver(self, text):
        if not text:
            return 'retained', '没有识别到文字。'
        if self.changed or self.writable and not self.same():
            return 'retained', '原文本框已失去焦点或发生变化。'
        if not self.writable:
            return 'retained', '目标是密码框、只读控件或无法验证的文本框。'
        if any(ord(character) < 32 for character in text):
            return 'retained', '转写含控制字符，请手动处理。'
        try:
            pattern = self.pattern(self.element)
            old = pattern.Current.Value
            value = self.replacement(old, text)
            if not self.same() or self.pattern(self.element).Current.Value != old:
                return 'retained', '文本框或草稿已变化。'
        except Exception:
            return 'retained', '无法确认目标仍可写或草稿光标可用。'
        try:
            pattern.SetValue(value)
            if pattern.Current.Value == value:
                return 'inserted', '已写入文本框。此目标未连接 Agent 结果接口。'
        except Exception:
            pass
        return 'unconfirmed', '目标未确认写入，转写已保留，请检查原文本框。'


class Automation:
    def __init__(self):
        import clr
        framework = 'Framework64' if struct.calcsize('P') == 8 else 'Framework'
        assemblies = Path(os.environ['WINDIR']) / 'Microsoft.NET' / framework / 'v4.0.30319' / 'WPF'
        for name in ('UIAutomationTypes', 'UIAutomationClient'):
            clr.AddReference(str(assemblies / (name + '.dll')))
        from System.Windows.Automation import (Automation as Focus, AutomationElement, AutomationFocusChangedEventHandler,
                                               ControlType, TextPattern, ValuePattern)
        from System.Windows.Automation.Text import TextPatternRangeEndpoint
        self.focus, self.handler = Focus, AutomationFocusChangedEventHandler
        self.element, self.edit = AutomationElement, ControlType.Edit
        self.value, self.text, self.endpoint = ValuePattern, TextPattern, TextPatternRangeEndpoint


def hotkey_loop(shutdown, request, notify):
    if not USER.RegisterHotKey(None, 1, 0x4003, 0x20):  # Alt | Ctrl | no repeat
        notify(HOTKEY + ' 已被占用，Windows 口述未开启。')
        return
    message = wintypes.MSG()
    task = None
    try:
        uia = Automation()
        while not shutdown.is_set():
            tick = USER.PeekMessageW(ctypes.byref(message), None, WM_HOTKEY, WM_HOTKEY, 1)
            if task and (tick or time.monotonic() >= task[3]):
                id_, target, listener, _ = task
                task = None
                try:
                    result = request('/api/dictation/' + id_ + '/finish', 'POST', timeout=35)
                    if shutdown.is_set():
                        break
                    status, detail = target.deliver(result['text'])
                    saved = request('/api/dictation/' + id_, 'PUT', {'status': status, 'detail': detail})
                    notify(saved['detail'])
                except OSError:
                    notify('口述未完成，请查看语音输入记录。')
                finally:
                    if listener is not None:
                        uia.focus.RemoveFocusChangedEventHandler(listener)
            elif tick:
                target = EditTarget(uia)
                listener = uia.handler(target.focus_changed) if target.writable else None
                if listener is not None:
                    uia.focus.AddFocusChangedEventHandler(listener)
                try:
                    result = request('/api/dictation', 'POST', {'target': target.name})
                    task = result['id'], target, listener, time.monotonic() + 25
                except OSError:
                    if listener is not None:
                        uia.focus.RemoveFocusChangedEventHandler(listener)
                    notify('口述未开启，请检查语音服务或录入状态。')
            shutdown.wait(0.05)
    except Exception:
        notify('Windows 口述暂不可用。')
    finally:
        USER.UnregisterHotKey(None, 1)
