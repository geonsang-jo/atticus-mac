"""Cohere protocol and PCM/VAD tests; no microphone, speakers, or model load."""
import os
import json
from pathlib import Path
import tempfile
import unittest

from tests import run_swift

ROOT = Path(__file__).resolve().parents[1]


class CohereNative(unittest.TestCase):
    def setUp(self):
        self.source = (ROOT / "Atticus.swift").read_text()

    def test_private_live_diagnostics_expire_and_overwrite_one_snapshot(self):
        self.assertTrue("final class WakeDiagnostics" in self.source, "bounded wake diagnostics are missing")
        diagnostic = self.source.split("final class WakeDiagnostics", 1)[1].split("final class CohereWake", 1)[0]
        native = 'import Foundation\nfinal class WakeDiagnostics' + diagnostic + '''
let folder=URL(fileURLWithPath:NSTemporaryDirectory()).appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at:folder,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
defer { try? FileManager.default.removeItem(at:folder) }
let debug=WakeDiagnostics(directory:folder)
debug.record("disabled",audioStartedAt:999,now:1000); debug.write(["pcmFrames":1],now:1000)
let output=folder.appendingPathComponent("wake-debug.json"), flag=folder.appendingPathComponent("wake-debug-until")
precondition(!FileManager.default.fileExists(atPath:output.path))
try "1003".write(to:flag,atomically:true,encoding:.utf8)
try FileManager.default.setAttributes([.posixPermissions:0o600,.modificationDate:Date(timeIntervalSince1970:1000)],ofItemAtPath:flag.path)
debug.record("pre-opt-in secret",audioStartedAt:999,now:1000)
debug.write(["pcmFrames":640,"latestRMS":Double.nan],now:1000)
var result=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(result["lastText"] is NSNull,"recorded audio from before activation")
debug.record(String(repeating:"가",count:500),audioStartedAt:1000,now:1000.1)
debug.write(["pcmFrames":1280,"latestRMS":Double.nan],now:1001.1)
result=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition((result["lastText"] as? String)?.count==300 && result["latestRMS"] is NSNull)
debug.write(["pcmFrames":2560],now:1001.2)
result=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(result["pcmFrames"] as? Int==1280,"debug exceeded 1Hz")
debug.record("last call",audioStartedAt:1001,now:1002.2); debug.write(["pcmFrames":1920],now:1002.2)
try "1005".write(to:flag,atomically:true,encoding:.utf8)
try FileManager.default.setAttributes([.posixPermissions:0o600,.modificationDate:Date(timeIntervalSince1970:1002.4)],ofItemAtPath:flag.path)
debug.record("old in-flight secret",audioStartedAt:1001,now:1002.5);debug.write(["pcmFrames":3200],now:1003.3)
result=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(result["lastText"] is NSNull,"renewed activation accepted an old in-flight result")
debug.record("new activation",audioStartedAt:1002.4,now:1003.4);debug.write(["pcmFrames":3840],now:1004.4)
result=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(result["lastText"] as? String=="new activation")
let before=try Data(contentsOf:output)
debug.record("expired secret",audioStartedAt:1004.5,now:1005); debug.write(["pcmFrames":9999],now:1005)
let after=try Data(contentsOf:output);precondition(after==before,"expired debug wrote a snapshot")
let attrs=try FileManager.default.attributesOfItem(atPath:output.path)
precondition((attrs[.posixPermissions] as! NSNumber).intValue==0o600)
try "1400".write(to:flag,atomically:true,encoding:.utf8)
try FileManager.default.setAttributes([.posixPermissions:0o600,.modificationDate:Date(timeIntervalSince1970:1006)],ofItemAtPath:flag.path)
precondition(!debug.isActive(now:1006),"accepted a flag over 300 seconds")
let files=try FileManager.default.contentsOfDirectory(atPath:folder.path).sorted()
precondition(files==["wake-debug-until","wake-debug.json"])
print("private bounded diagnostic checked")
'''
        self.assertIn("private bounded diagnostic checked", run_swift(self, native))

    def test_wake_timer_runs_in_event_tracking_and_pcm_metrics_cover_gate(self):
        wake = self.source.split("final class CohereWake {", 1)[1].split("// MARK: end Cohere", 1)[0]
        self.assertIn("RunLoop.main.add(timer, forMode: .common)", wake)
        outer = self.source.split("let app = App()\n", 1)[1].split("let agentsUI", 1)[0]
        pcm = self.source.split("final class CoherePCM", 1)[1].split("final class WakeDiagnostics", 1)[0]
        native = 'import Foundation\nimport CoreFoundation\nimport AVFAudio\nfinal class CoherePCM' + pcm + '''
let mode=RunLoop.Mode("NSEventTrackingRunLoopMode")
CFRunLoopAddCommonMode(CFRunLoopGetMain(),CFRunLoopMode(rawValue:mode.rawValue as CFString))
var ordinary=0, common=0
let a=Timer(timeInterval:0.01,repeats:true){_ in ordinary += 1}
let b=Timer(timeInterval:0.01,repeats:true){_ in common += 1}
RunLoop.main.add(a,forMode:.default); RunLoop.main.add(b,forMode:.common)
final class FakeWakeReceiver { var ticks=0;func wakeTick() { ticks += 1 } }
let app=FakeWakeReceiver()
''' + outer + '''
let end=Date().addingTimeInterval(1.1)
while Date()<end { RunLoop.main.run(mode:mode,before:end) }
a.invalidate();b.invalidate();precondition(ordinary==0 && common>0)
print("outer wakeTick",app.ticks>0)
let audio=CoherePCM(capacity:64000,threshold:0.0015)
audio.append(Array(repeating:0,count:640),now:1)
var stats=audio.diagnostics(now:1)
precondition(stats["pcmBuffers"] as? Int==1 && stats["pcmFrames"] as? Int==640 && stats["gateBuffers"] as? Int==0)
audio.append(Array(repeating:0.02,count:1600),now:2);stats=audio.diagnostics(now:2.5)
precondition(stats["gateBuffers"] as? Int==1 && stats["lastVoiceAge"] as? Double==0.5)
precondition(abs((stats["latestRMS"] as! Double)-0.02)<0.00001)
print("common-mode timer and gate metrics checked")
'''
        output = run_swift(self, native)
        self.assertIn("outer wakeTick true", output)
        self.assertIn("common-mode timer and gate metrics checked", output)

    def test_selected_engine_replaces_wake_and_foreground_without_apple_fallback(self):
        self.assertIn("final class CohereWorker", self.source)
        wake = self.source.split("final class WakeSpeech", 1)[1].split("final class App:", 1)[0]
        self.assertIn("CohereWake", wake)
        start = self.source.split("    func start(dictate: Bool", 1)[1].split("    func heard(", 1)[0]
        self.assertIn('let cohere = Prefs.str("speechModel") == "cohere"', start)
        self.assertIn("!whisper && !cohere && speechFormat == nil", start)
        self.assertIn("if whisper || cohere", start)
        self.assertIn("cohereAudio.shouldEndUtterance", start)
        self.assertIn("!cohere && !quiet && !dictate", start)
        stop = self.source[self.source.index("final class App:"):].split("    func stop() {", 1)[1]
        self.assertIn("if cohereListen { stopCohere(); return }", stop)
        suspend = self.source.split("    func prepareForInactiveSession()", 1)[1].split("    // Hold to talk", 1)[0]
        self.assertIn("engine.isRunning || releasePending || dictating { hush() }", suspend)
        self.assertIn("let coherePCM = cohereAudio", start)
        self.assertIn("clickTalk && cohereAudio.shouldEndUtterance()", start)

    def test_rolling_window_and_utterance_endpoint_do_not_decode_silence(self):
        self.assertIn("final class CoherePCM", self.source)
        pcm = self.source.split("final class CoherePCM", 1)[1].split("final class CohereWake", 1)[0]
        native = "import Foundation\nimport AVFAudio\nfinal class CoherePCM" + pcm + '''
let wake=CoherePCM(capacity:64000)
wake.append(Array(repeating:0,count:16000),now:1)
print(wake.wakeWindow(now:1) == nil)
wake.append(Array(repeating:0.02,count:16000),now:2)
print(wake.wakeWindow(now:2)?.count == 32000)
print(wake.wakeWindow(now:4) == nil)
wake.append(Array(repeating:0.02,count:96000),now:5)
print(wake.snapshot().count == 64000)
let command=CoherePCM(capacity:480000)
command.append(Array(repeating:0,count:16000),now:1)
print(!command.hasVoice && !command.shouldEndUtterance(now:3))
command.append(Array(repeating:0.02,count:8000),now:4)
print(!command.shouldEndUtterance(now:4.5),command.shouldEndUtterance(now:4.81))
command.reset(); print(!command.hasVoice && command.snapshot().isEmpty)
let quietWake=CoherePCM(capacity:64000,threshold:0.0015)
quietWake.append(Array(repeating:0.0001,count:16000),now:1)
print(quietWake.wakeWindow(now:1) == nil)
quietWake.append(Array(repeating:0.002,count:16000),now:2)
print(quietWake.wakeWindow(now:2) != nil)
let cue=CoherePCM(capacity:480000)
cue.ignoreBefore(2); cue.append(Array(repeating:0.5,count:16000),now:1)
print(!cue.hasVoice && cue.snapshot().isEmpty)
cue.append(Array(repeating:0.02,count:16000),now:2.1); print(cue.hasVoice)
'''
        self.assertEqual(run_swift(self, native).splitlines(), ["true"] * 5 + ["true true"] + ["true"] * 5)

    def test_wake_window_keeps_retained_voice_after_timer_jitter(self):
        pcm = self.source.split("final class CoherePCM", 1)[1].split("final class WakeDiagnostics", 1)[0]
        native = "import Foundation\nimport AVFAudio\nfinal class CoherePCM" + pcm + '''
let audio=CoherePCM(capacity:64000,threshold:0.0015); var now=0.0
for _ in 0..<37 { now += 0.04; audio.append(Array(repeating:0.02,count:640),now:now) }
let voiceFrames=audio.snapshot().count
for _ in 0..<47 { now += 0.04; audio.append(Array(repeating:0,count:640),now:now) }
print(audio.snapshot().filter { $0 != 0 }.count==voiceFrames)
print(audio.wakeWindow(now:now) != nil)
print(audio.wakeWindow(now:now+1.21) == nil)
for _ in 0..<100 { now += 0.04; audio.append(Array(repeating:0,count:640),now:now) }
print(audio.wakeWindow(now:now) == nil)
'''
        self.assertEqual(run_swift(self, native).splitlines(), ["true"] * 4)

    def test_wake_decode_gate_accepts_new_voice_and_only_one_final_context(self):
        pcm = self.source.split("final class CoherePCM", 1)[1].split("final class WakeDiagnostics", 1)[0]
        native = "import Foundation\nimport AVFAudio\nfinal class CoherePCM" + pcm + '''
let audio=CoherePCM(capacity:64000,threshold:0.0015); var gate=CoherePCM.DecodeGate()
audio.append(Array(repeating:0,count:16000),now:1); print(audio.wakeSnapshot(now:1) == nil)
audio.append(Array(repeating:0.02,count:8000),now:2)
let partial=audio.wakeSnapshot(now:2)!
print(!partial.trailing && gate.accept(partial),!gate.accept(partial))
let delayedSamePCM=audio.wakeSnapshot(now:2.8)!
print(!delayedSamePCM.trailing,!gate.accept(delayedSamePCM))
audio.append(Array(repeating:0,count:4800),now:3.1)
let final=audio.wakeSnapshot(now:3.1)!
print(final.trailing && gate.accept(final),!gate.accept(final))
audio.append(Array(repeating:0,count:640),now:3.14)
print(!gate.accept(audio.wakeSnapshot(now:3.14)!))
audio.append(Array(repeating:0.02,count:3200),now:3.34)
print(gate.accept(audio.wakeSnapshot(now:3.34)!))
let delayed=CoherePCM(capacity:64000,threshold:0.0015);var delayedGate=CoherePCM.DecodeGate()
delayed.append(Array(repeating:0.02,count:23680),now:1.48)
delayed.append(Array(repeating:0,count:30080),now:3.36)
let ended=delayed.wakeSnapshot(now:3.36)!
print(ended.trailing && delayedGate.accept(ended),!delayedGate.accept(ended))
'''
        self.assertEqual(run_swift(self, native).splitlines(), ["true", "true true", "true true", "true true", "true", "true", "true true"])

    def test_slow_wake_request_keeps_one_pending_ended_call_after_ring_eviction(self):
        pcm = self.source.split("final class CoherePCM", 1)[1].split("final class WakeDiagnostics", 1)[0]
        native = 'import Foundation\nimport AVFAudio\nfinal class CoherePCM' + pcm + '''
let audio=CoherePCM(capacity:64000,threshold:0.0015)
var pending=CoherePCM.PendingWake(),now=0.0,inFlight=true,requests=[[Float]]()
func tick() {
    pending.observe(audio.wakeSnapshot(now:now))
    if !inFlight,let window=pending.take() { requests.append(window.samples);inFlight=true }
}
func append(_ value:Float,_ count:Int) {
    for _ in 0..<count { now += 0.04;audio.append(Array(repeating:value,count:640),now:now);tick() }
}
append(0.003,25); _ = pending.take() // previous noise request is already in flight
append(0,10);append(0.2,37);append(0,100)
precondition(audio.snapshot().filter{$0==0.2}.isEmpty && audio.wakeSnapshot(now:now)==nil)
precondition(requests.isEmpty && pending.window!.samples.count<=64000)
inFlight=false;tick()
precondition(requests.count==1 && requests[0].filter{$0==0.2}.count==37*640,"slow decode lost the intervening call")
inFlight=false;tick();precondition(requests.count==1,"ended call was submitted twice")
append(0.2,10);pending = .init() // cancellation discards the bounded pending slot and dedup state
precondition(pending.take()==nil)
let fresh=CoherePCM(capacity:64000,threshold:0.0015)
fresh.append(Array(repeating:0.02,count:8000),now:100)
pending.observe(fresh.wakeSnapshot(now:100));precondition(pending.take() != nil)
pending.observe(fresh.wakeSnapshot(now:100));precondition(pending.take()==nil)
fresh.append(Array(repeating:0,count:4000),now:100.25)
pending.observe(fresh.wakeSnapshot(now:100.25));precondition(pending.take()!.trailing)
pending.observe(fresh.wakeSnapshot(now:100.25));precondition(pending.take()==nil)
print("bounded delayed wake, final context, dedup and cancellation checked")
'''
        self.assertIn("bounded delayed wake", run_swift(self, native))
        wake = self.source.split("final class CohereWake {", 1)[1].split("// MARK: end Cohere", 1)[0]
        self.assertLess(wake.index("pending.observe("), wake.index("self.request == nil"))
        self.assertIn("pending = .init()", wake.split("func stop()", 1)[1].split("func start(", 1)[0])

    def test_worker_token_budget_and_optional_result_metrics(self):
        worker = self.source.split("final class CohereWorker", 1)[1].split("final class CoherePCM", 1)[0]
        script = '''import json,sys
print(json.dumps({"type":"ready","sampleRate":16000,"model":"mlx-community/cohere-transcribe-2.0-bf16","revision":"238024eb52ebbcdda2d2aa90dc5c6bc8f178106b"}),flush=True)
for index,line in enumerate(sys.stdin):
 r=json.loads(line);assert r["maxTokens"]==(64 if index==0 else 256)
 fields=[{"modelSeconds":.125,"generationTokens":8},{"modelSeconds":True,"generationTokens":1.5},{"modelSeconds":-1,"generationTokens":-1},{}][index]
 print(json.dumps({"type":"result","id":r["id"],"text":"checked",**fields}),flush=True)
'''
        native = 'import Foundation\nlet dir="unused"\nfinal class CohereWorker' + worker + '''
let worker=CohereWorker(makeProcess:{
    let p=Process();p.executableURL=URL(fileURLWithPath:"/usr/bin/python3");p.arguments=["-u","-c",SCRIPT];return p
},startupTimeout:2,requestTimeout:2)
let end=Date().addingTimeInterval(5);var ready=false,done=0,errors=0
_ = worker.warm { if case .success = $0 { ready=true } }
while !ready && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(ready)
for index in 0..<4 {
    _ = worker.transcribe(Array(repeating:0.02,count:8000),maxTokens:index==0 ? 64:256) { result in
        guard case .success = result else { preconditionFailure("request failed") }
        if index==0 { precondition(worker.lastModelSeconds==0.125 && worker.lastGenerationTokens==8) }
        else { precondition(worker.lastModelSeconds==nil && worker.lastGenerationTokens==nil,"invalid or stale metrics") }
        done += 1
    }
    while done<=index && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
}
for budget in [0,257] {
    _ = worker.transcribe([0.02],maxTokens:budget) { if case .failure = $0 { errors += 1 } }
}
while errors<2 && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(done==4 && errors==2)
worker.stop();print("token budget and optional finite metrics checked")
'''
        native = native.replace("SCRIPT", json.dumps(script))
        self.assertIn("token budget and optional finite metrics checked", run_swift(self, native))

    def test_wake_snapshot_keeps_oldest_audio_time_across_capture_gap(self):
        classes = self.source.split("final class CoherePCM", 1)[1].split("final class CohereWake", 1)[0]
        native = "import Foundation\nimport AVFAudio\nfinal class CoherePCM" + classes + '''
let audio=CoherePCM(capacity:64000,threshold:0.0015)
audio.append(Array(repeating:0.02,count:8000),now:10)
audio.append(Array(repeating:0.02,count:1600),now:12.6)
let snapshot=audio.wakeSnapshot(now:12.6)!
precondition(abs(snapshot.startedAt-9.5)<0.000001,"capture gap was compressed out of the audio timeline")
let trimmed=CoherePCM(capacity:8000,threshold:0.0015)
trimmed.append(Array(repeating:0.02,count:8000),now:10)
trimmed.append(Array(repeating:0.02,count:1600),now:12.6)
precondition(abs(trimmed.wakeSnapshot(now:12.6)!.startedAt-9.6)<0.000001,"partial span trim lost its timestamp")
let folder=URL(fileURLWithPath:NSTemporaryDirectory()).appendingPathComponent(UUID().uuidString)
try FileManager.default.createDirectory(at:folder,withIntermediateDirectories:false,attributes:[.posixPermissions:0o700])
defer { try? FileManager.default.removeItem(at:folder) }
let flag=folder.appendingPathComponent("wake-debug-until"), output=folder.appendingPathComponent("wake-debug.json")
try "1020".write(to:flag,atomically:true,encoding:.utf8)
try FileManager.default.setAttributes([.posixPermissions:0o600,.modificationDate:Date(timeIntervalSince1970:1011)],ofItemAtPath:flag.path)
let debug=WakeDiagnostics(directory:folder)
debug.record("old audio before activation",audioStartedAt:1000+snapshot.startedAt,now:1013)
debug.write(["pcmFrames":snapshot.samples.count],now:1013)
var json=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(json["lastText"] is NSNull,"old audio became opt-in after a capture gap")
audio.append(Array(repeating:0.02,count:64000),now:17)
let fresh=audio.wakeSnapshot(now:17)!
precondition(abs(fresh.startedAt-13)<0.000001)
debug.record("new audio after activation",audioStartedAt:1000+fresh.startedAt,now:1017)
debug.write(["pcmFrames":fresh.samples.count],now:1017)
json=try JSONSerialization.jsonObject(with:Data(contentsOf:output)) as! [String:Any]
precondition(json["lastText"] as? String=="new audio after activation")
print("capture-gap privacy timeline checked")
'''
        self.assertIn("capture-gap privacy timeline checked", run_swift(self, native))

    def test_worker_serializes_requests_ignores_wrong_ids_and_cancels_stale_callbacks(self):
        self.assertIn("final class CohereWorker", self.source)
        worker = self.source.split("final class CohereWorker", 1)[1].split("final class CoherePCM", 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "worker.py"
            path.write_text('''import json,sys,time,base64
print(json.dumps({"type":"ready","sampleRate":16000,"model":"mlx-community/cohere-transcribe-2.0-bf16","revision":"238024eb52ebbcdda2d2aa90dc5c6bc8f178106b"}),flush=True)
for line in sys.stdin:
 r=json.loads(line)
 assert r["language"]=="ko" and r["sampleRate"]==16000
 assert len(base64.b64decode(r["audio"]))==32000
 print(json.dumps({"type":"result","id":"stale","text":"wrong"}),flush=True)
 time.sleep(.03)
 print(json.dumps({"type":"result","id":r["id"],"text":"한국어 요청"}),flush=True)
''')
            native = 'import Foundation\nlet dir="unused"\nfinal class CohereWorker' + worker + '''
let worker=CohereWorker(makeProcess:{
    let p=Process(); p.executableURL=URL(fileURLWithPath:"/usr/bin/python3"); p.arguments=[CommandLine.arguments[1]]; return p
},startupTimeout:2,requestTimeout:2)
var ready=false, cancelledCalled=false, result=""
_ = worker.warm { r in if case .success = r { ready=true } }
let until=Date().addingTimeInterval(4)
while !ready && Date()<until { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(ready)
let stale=worker.transcribe(Array(repeating:0.02,count:8000),language:"ko") { _ in cancelledCalled=true }
worker.cancel(stale)
_ = worker.transcribe(Array(repeating:0.02,count:8000),language:"ko") { r in if case .success(let text)=r { result=text } }
while result.isEmpty && Date()<until { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(result=="한국어 요청" && !cancelledCalled)
worker.stop(); print("serialized stale-safe results")
'''
            # run_swift uses a generated binary without arguments; inject the file path as a Swift literal.
            native = native.replace('CommandLine.arguments[1]', '"' + str(path) + '"')
            self.assertIn("serialized stale-safe results", run_swift(self, native))

    def test_worker_rejects_wrong_model_and_times_out_without_orphaned_requests(self):
        worker = self.source.split("final class CohereWorker", 1)[1].split("final class CoherePCM", 1)[0]
        native = 'import Foundation\nlet dir="unused"\nfinal class CohereWorker' + worker + '''
func process(_ script:String)->Process {
    let p=Process(); p.executableURL=URL(fileURLWithPath:"/usr/bin/python3"); p.arguments=["-u","-c",script]; return p
}
var wrongReady=false,wrongError=""
let wrong=CohereWorker(makeProcess:{process("import json,time; print(json.dumps({'type':'ready','sampleRate':16000,'model':'wrong','revision':'wrong'})); time.sleep(2)")},startupTimeout:1,requestTimeout:0.1)
_ = wrong.warm { r in switch r { case .success: wrongReady=true; case .failure(let e): wrongError=e.localizedDescription } }
let end=Date().addingTimeInterval(3)
while wrongError.isEmpty && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(!wrongReady && !wrong.isReady && wrongError.contains("revision"))
var ready=false, failure=""
let silent=CohereWorker(makeProcess:{process("import json,sys,time; print(json.dumps({'type':'ready','sampleRate':16000,'model':'mlx-community/cohere-transcribe-2.0-bf16','revision':'238024eb52ebbcdda2d2aa90dc5c6bc8f178106b'})); sys.stdin.readline(); time.sleep(5)")},startupTimeout:1,requestTimeout:0.1)
_ = silent.warm { r in if case .success = r { ready=true } }
while !ready && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(ready)
_ = silent.transcribe(Array(repeating:0.02,count:8000)) { r in if case .failure(let e)=r { failure=e.localizedDescription } }
while failure.isEmpty && Date()<end { RunLoop.current.run(until:Date().addingTimeInterval(0.01)) }
precondition(!silent.isReady && failure.contains("초과"))
silent.stop(); wrong.stop(); print("model pin and timeout checked")
'''
        self.assertIn("model pin and timeout checked", run_swift(self, native))

    def test_delayed_foreground_reply_cannot_commit_after_cancel_or_route_change(self):
        method = self.source.split("    func stopCohere()", 1)[1].split("    func stop()", 1)[0]
        native = '''import Foundation
enum Prefs { static func str(_ key:String)->String { "ko-KR" } }
final class CohereWorker {
    static let shared=CohereWorker(); var callback:((Result<String,Error>)->Void)?; var language=""
    func transcribe(_ pcm:[Float],language:String,done:@escaping(Result<String,Error>)->Void)->String {
        self.language=language; callback=done; return "request"
    }
}
struct Audio { var hasVoice=true; func snapshot()->[Float] { Array(repeating:0.02,count:8000) }; func reset() {} }
final class Engine { var isRunning=true; func stop(completion:()->Void) { isRunning=false; completion() } }
struct Pen { func stop(fade:Bool) {} }
struct Quiet { func end() {} }
struct Trace { func mark(_ stage:String) {} }
final class App {
    let engine=Engine(),talkPen=Pen(),quietAudio=Quiet(),cohereAudio=Audio()
    var releasePending=false,busy=false,talkReleased=false,dictating=false,cohereListen=true,clickTalk=true,toggleTalk=false
    var listenID=1,stops=0,finishes=0,route=true,dictateSeconds=0.0,began=Date(),dictateReleased=Date()
    var cohereRequest:String?,quiet:DispatchWorkItem?,speechIssue:String?,speechTrace:Trace?,text=""
    func recordingRouteIsCurrent()->Bool { if !route { hush() }; return route }
    func hush() { listenID += 1; releasePending=false; busy=false }
    func releaseKeys() {}; func wakeTick() {}; func js(_ action:String,_ value:String="") {}
    func finish() { finishes += 1 }; func finishDictation() { finishes += 1 }
    func stopCohere()''' + method + '''}
let cancelled=App(); cancelled.stopCohere(); let late=CohereWorker.shared.callback
cancelled.hush(); late?(.success("유튜브 재생해줘")); precondition(cancelled.finishes==0)
let moved=App(); moved.stopCohere(); moved.route=false
CohereWorker.shared.callback?(.success("유튜브 재생해줘")); precondition(moved.finishes==0 && !moved.releasePending)
let valid=App(); valid.stopCohere(); CohereWorker.shared.callback?(.success("유튜브 멈춰줘"))
precondition(valid.finishes==1 && valid.text=="유튜브 멈춰줘" && CohereWorker.shared.language=="ko")
print("delayed reply commit guards checked")
'''
        self.assertIn("delayed reply commit guards checked", run_swift(self, native))

    @unittest.skipUnless(os.environ.get("ATTICUS_TEST_COHERE") == "1", "opt-in local cached Cohere model, file audio only")
    def test_real_worker_matches_rolling_file_pcm_and_transcribes_command(self):
        block = self.source.split("// MARK: Cohere", 1)[1].split("// MARK: end Cohere", 1)[0]
        matcher = self.source.split("    static func hasWakeWord(", 1)[1].split("    func stopWake(", 1)[0]
        audio = ROOT / "work/cohere-nano-eval/audio"
        self.assertTrue((audio / "01.wav").is_file())
        native = '''import Foundation
import AVFAudio
struct AVCaptureDevice { let localizedName="File-backed PCM" }
final class Mic {
    var running=true
    func stop() { running=false }
    func start(_ device:AVCaptureDevice,sampleRate:Double,_ send:@escaping(AVAudioPCMBuffer)->Void,completion:@escaping(Result<Void,Error>)->Void) {
        DispatchQueue.global().async {
            do {
                let file=try AVAudioFile(forReading:URL(fileURLWithPath:WAKE_FILE)),format=file.processingFormat
                for _ in 0..<250 {
                    if !self.running { return }
                    let b=AVAudioPCMBuffer(pcmFormat:format,frameCapacity:AVAudioFrameCount(format.sampleRate/25))!
                    if file.framePosition<file.length { try file.read(into:b) }
                    else { b.frameLength=b.frameCapacity; b.floatChannelData![0].initialize(repeating:0,count:Int(b.frameLength)) }
                    send(b); Thread.sleep(forTimeInterval:0.04)
                }
            } catch { completion(.failure(error)) }
        }
        completion(.success(()))
    }
}
let dir=RESOURCE_DIR
''' + block + '\nstruct Matcher { static func hasWakeWord(' + matcher + '''}
let mic=Mic(), wake=CohereWake(); var ready=false, matched=false, error="", command=""
wake.start(mic,device:AVCaptureDevice(),locale:Locale(identifier:"ko-KR"),ready:{ready=true},heard:{ text in
    print("rolling heard",text)
    if Matcher.hasWakeWord(text,word:"헤이 애티커스") { matched=true }
},failed:{error=$0})
let deadline=Date().addingTimeInterval(90)
while !matched && error.isEmpty && Date()<deadline { RunLoop.current.run(until:Date().addingTimeInterval(0.05)) }
mic.stop(); wake.stop(); precondition(ready && matched && error.isEmpty,error)
let file=try AVAudioFile(forReading:URL(fileURLWithPath:COMMAND_FILE))
let b=AVAudioPCMBuffer(pcmFormat:file.processingFormat,frameCapacity:AVAudioFrameCount(file.length))!
try file.read(into:b); let pcm=CoherePCM(capacity:480000); pcm.append(b)
_ = CohereWorker.shared.transcribe(pcm.snapshot(),language:"ko") { result in
    switch result { case .success(let text):command=text; case .failure(let e):error=e.localizedDescription }
}
while command.isEmpty && error.isEmpty && Date()<deadline { RunLoop.current.run(until:Date().addingTimeInterval(0.05)) }
CohereWorker.shared.stop(); precondition(command.contains("유튜브") && command.contains("멈"),command+error)
print("file-only wake and command checked",command)
'''
        for token, value in {"WAKE_FILE": str(audio / "01.wav"), "COMMAND_FILE": str(audio / "02.wav"), "RESOURCE_DIR": str(ROOT)}.items():
            native = native.replace(token, json.dumps(value, ensure_ascii=False))
        output = run_swift(self, native, timeout=100)
        print(output.strip())
        self.assertIn("file-only wake and command checked", output)


if __name__ == "__main__":
    unittest.main()
