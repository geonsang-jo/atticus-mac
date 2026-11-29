"""Output-route changes with fake devices; never opens audio hardware."""
from pathlib import Path
import unittest

from tests import run_swift

ROOT = Path(__file__).resolve().parents[1]


class MicRouteLifecycle(unittest.TestCase):
    def setUp(self):
        self.source = (ROOT / "Atticus.swift").read_text()

    def test_capture_callers_never_fall_back_to_the_system_input(self):
        wake = self.source.split("    func wakeTick()", 1)[1].split("    func enableWakeWord(", 1)[0]
        start = self.source.split("    func start(dictate: Bool", 1)[1].split("    func heard(", 1)[0]
        for body in (wake, start):
            self.assertNotIn("AVCaptureDevice.default(for: .audio)", body)
        self.assertIn("출력 기기에 연결된 마이크", wake)
        self.assertIn("출력 기기에 연결된 마이크", start)

    def test_foreground_route_change_discards_unconfirmed_words_including_finalization(self):
        self.assertIn("    func recordingRouteIsCurrent() -> Bool", self.source)
        method = self.source.split("    func recordingRouteIsCurrent() -> Bool", 1)[1].split("    func clickMicrophone(", 1)[0]
        native = '''import Foundation
enum Prefs { static var microphone = "automatic"; static func str(_ key:String)->String { microphone } }
var selected: String? = "headset"
struct Device { let uid:String }
func listenMic()->Device? { selected.map { Device(uid:$0) } }
struct AVCaptureDevice { let uniqueID:String; init?(uniqueID:String) { self.uniqueID=uniqueID } }
final class Engine { var isRunning=true; var deviceUID:String?="headset" }
final class App {
    let engine=Engine()
    var releasePending=false, text="unconfirmed request", wakeRetry=Date.distantFuture, wakeBackoff=8.0, wakeStatus=""
    var cancelled=0, messages:[String]=[]
    func hush() { cancelled += 1; engine.isRunning=false; releasePending=false }
    func js(_ action:String,_ text:String) { messages.append(text) }
    func hide(after:Double) {}
    func recordingRouteIsCurrent() -> Bool''' + method + '''}
let same=App(); print(same.recordingRouteIsCurrent(),same.cancelled)
selected="display"
let changed=App(); print(changed.recordingRouteIsCurrent(),changed.cancelled,changed.text.isEmpty,changed.wakeRetry < Date())
let finalizing=App(); finalizing.engine.isRunning=false; finalizing.releasePending=true
print(finalizing.recordingRouteIsCurrent(),finalizing.cancelled,finalizing.text.isEmpty)
selected=nil
let missing=App(); print(missing.recordingRouteIsCurrent(),missing.cancelled,missing.messages.contains { $0.contains("출력 기기에 연결된 마이크") })
Prefs.microphone="manual-headset"
selected="headset"
let manual=App(); print(manual.recordingRouteIsCurrent(),manual.cancelled,manual.engine.isRunning)
Prefs.microphone="missing-manual"
let fallback=App(); print(fallback.recordingRouteIsCurrent(),fallback.cancelled)
selected="display"
let fallbackChanged=App(); print(fallbackChanged.recordingRouteIsCurrent(),fallbackChanged.cancelled,fallbackChanged.text.isEmpty)
selected=nil
let fallbackMissing=App(); print(fallbackMissing.recordingRouteIsCurrent(),fallbackMissing.cancelled,fallbackMissing.text.isEmpty)
Prefs.microphone="automatic"
let idle=App(); idle.engine.isRunning=false; print(idle.recordingRouteIsCurrent(),idle.cancelled)
'''
        output = run_swift(self, native)
        self.assertEqual(output.splitlines(), ["true 0", "false 1 true true", "false 1 true",
                                              "false 1 true", "true 0 true", "true 0", "false 1 true",
                                              "false 1 true", "true 0"])
        wake = self.source.split("    func wakeTick()", 1)[1].split("    func enableWakeWord(", 1)[0]
        self.assertLess(wake.index("recordingRouteIsCurrent()"), wake.index("wakeBlocker"))
        start = self.source.split("    func start(dictate: Bool", 1)[1].split("    func heard(", 1)[0]
        timer = start.split("Timer.scheduledTimer(withTimeInterval: 0.15", 1)[1]
        self.assertLess(timer.index("recordingRouteIsCurrent()"), timer.index("sampleTalkPointer()"))
        once = self.source.split("        let once: (Bool) -> Void", 1)[1].split("        if whisperListen", 1)[0]
        self.assertLess(once.index("recordingRouteIsCurrent()"), once.index("finishDictation()"))

    def test_meeting_rejects_missing_selected_input_before_opening_capture(self):
        start = self.source.split("final class MeetingAudio:", 1)[1].split("    func stop()", 1)[0]
        self.assertIn("micFeed == nil ||", start)
        guard = start.split(" async throws {", 1)[1].split("        self.microphoneID", 1)[0]
        native = '''import Foundation
var opened=0
func start(_ micFeed:Bool?, microphoneID:String?) throws {
''' + guard + '''
    opened += 1
}
for (feed,id):(Bool?,String?) in [(true,nil),(true,""),(true,"headset"),(nil,nil)] {
    do { try start(feed,microphoneID:id); print("opened",opened) }
    catch { print("rejected",opened) }
}
'''
        self.assertEqual(run_swift(self, native).splitlines(), ["rejected 0", "rejected 0", "opened 1", "opened 2"])

    def test_meeting_route_change_pauses_instead_of_silently_using_previous_input(self):
        self.assertIn("    func microphoneRouteIsCurrent() -> Bool", self.source)
        method = self.source.split("    func microphoneRouteIsCurrent() -> Bool", 1)[1].split("    func speech(", 1)[0]
        native = '''import Foundation
enum Prefs { static var microphone="automatic"; static func str(_ key:String)->String { microphone } }
var selected:String?="headset"
struct Device { let uid:String }
func listenMic()->Device? { selected.map { Device(uid:$0) } }
final class Audio { var microphoneID:String?="headset" }
final class Meeting {
    var running=true, demo=false, audio:Audio?=Audio(), pauses=0, generation=1, notices:[String]=[]
    func stop(paused:Bool=false) { if paused { pauses += 1 }; running=false; generation += 1; audio=nil }
    func js(_ action:String,_ message:String) { notices.append(message) }
    func microphoneRouteIsCurrent() -> Bool''' + method + '''}
let same=Meeting(); print(same.microphoneRouteIsCurrent(),same.pauses)
selected="new-headset"
let changed=Meeting(); print(changed.microphoneRouteIsCurrent(),changed.pauses,changed.generation,changed.running)
selected=nil
let missing=Meeting(); print(missing.microphoneRouteIsCurrent(),missing.pauses,missing.notices.contains { $0.contains("재개") })
Prefs.microphone="manual-headset"
selected="headset"
let manual=Meeting(); print(manual.microphoneRouteIsCurrent(),manual.pauses)
Prefs.microphone="missing-manual"
let fallback=Meeting(); print(fallback.microphoneRouteIsCurrent(),fallback.pauses)
selected="new-headset"
let fallbackChanged=Meeting(); print(fallbackChanged.microphoneRouteIsCurrent(),fallbackChanged.pauses,fallbackChanged.running)
selected=nil
let fallbackMissing=Meeting(); print(fallbackMissing.microphoneRouteIsCurrent(),fallbackMissing.pauses,fallbackMissing.running)
Prefs.microphone="automatic"
let demo=Meeting(); demo.demo=true; print(demo.microphoneRouteIsCurrent(),demo.pauses)
let preparing=Meeting(); preparing.audio=nil; print(preparing.microphoneRouteIsCurrent(),preparing.pauses)
'''
        self.assertEqual(run_swift(self, native).splitlines(), ["true 0", "false 1 2 false", "false 1 true",
                                                               "true 0", "true 0", "false 1 false",
                                                               "false 1 false", "true 0", "true 0"])
        meeting = self.source.split("final class MeetingCopilot:", 1)[1]
        timer = meeting.split("timer = Timer.scheduledTimer(withTimeInterval: 1", 1)[1].split("    func microphoneRouteIsCurrent", 1)[0]
        self.assertIn("microphoneRouteIsCurrent()", timer)
        speech = meeting.split("    func speech(", 1)[1].split("    func heard(", 1)[0]
        self.assertIn("microphoneRouteIsCurrent()", speech)


if __name__ == "__main__":
    unittest.main()
