"""播放层：课时状态机（state_machine）、播放器控制（video_control）、单课时播放内核（lesson_runner）。

分层：

* :mod:`core.playback.state_machine` —— 纯函数状态机（迁移表 + 下一步动作），无 IO；
* :mod:`core.playback.video_control` —— ``<video>`` 的最小读写（静音/倍速/play/seek/读时长），无等待；
* :mod:`core.playback.lesson_runner` —— 单课时播放循环（有界重试、停滞、干扰、完成判定），
  只用 :mod:`core.events` 已有事件与 UI 对话。
"""