"""Source-checked, printable JSON wire-contract appendix. No services are imported."""
from pathlib import Path
import ast
import json
import re
import textwrap

V = Path(__file__).resolve().parents[2]
E = V.parent / 'msu-neuro-experiment-server'
PAGES = []
EXAMPLES = []

def b(title, endpoint='', data=None, notes='', lines=None):
    if data is not None:
        # All sample messages are genuine JSON, never JSON with comments/ellipsis tokens.
        json.loads(json.dumps(data, allow_nan=False))
        EXAMPLES.append(data)
    return dict(title=title, endpoint=endpoint, data=data, notes=notes, lines=lines)

def page(title, subtitle, left, right, sources):
    PAGES.append(dict(title=title, subtitle=subtitle, left=left, right=right, sources=sources))

def route_lines(paths):
    out=[]
    for path in paths:
        tree=ast.parse(path.read_text(encoding='utf-8-sig'))
        found=[]
        for n in ast.walk(tree):
            if not isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)): continue
            for d in n.decorator_list:
                if isinstance(d,ast.Call) and isinstance(d.func,ast.Attribute) and d.func.attr in ('get','post','put','delete','patch','websocket') and d.args and isinstance(d.args[0],ast.Constant):
                    found.append((n.lineno,('WS' if d.func.attr=='websocket' else d.func.attr.upper())+' '+d.args[0].value))
        out.extend(s for _,s in sorted(found))
    return list(dict.fromkeys(out))

IDS={'arena_id':'arena_1','protocol_id':'openfield','rat_id':'KK3','operator_id':'ab'}
EXP='2026_10_15_session_1'
RID='recording_00001_2026.10.15_10.00'
PREFIX='experiment_data/arena_1/openfield/KK3/'+EXP
REC={'active':True,'experiment_id':EXP,'recording_id':RID,'archive_prefix':PREFIX,'identity':IDS,'started_utc_ns':'1792058400000000000','rel_ns':'41200000000'}
CAP={'state':'running','mode':'camera','detail':''}
MODEL={'state':'ready','detail':''}
POINTS=[{'name':'feeder_2','x':0.2,'y':0.6},{'name':'feeder_3','x':0.8,'y':0.6}]
NAMES=['nose','l_eye','r_eye','neck','back','tail','f_l_paw','f_r_paw']
THRESH={'delta_angle':20.0,'feeder_radius_px':90.0,'wall_margin_px':40.0}
BRIDGE={'enabled':True,'connected':True,'bas_ws_url':'ws://bas:8994/ws','last_sound_state':'off','last_sound_utc_ns':'1792058441200000000','last_feed_utc_ns':None,'last_reward_site':None}
ARCHIVE={'bas_journal_offset':1024,'last_export_path':None,'last_s3_uri':None,'last_error':None,'s3_enabled':True,'s3_configured':True,'s3_bucket':'example-archive','s3_endpoint_url':'https://s3.example.invalid','last_export_recording_id':None,'last_export_filename':None,'last_archive_prefix':None,'last_archive_result':None,'uploaded_count':0}
STIM={'vest':{'state':'off'},'neuro':{'state':'off'},'sound':{'state':'on'}}
REWARD={'feed_now':False,'feeder':None,'reason':'not_at_reward_site'}
HISTORY={k:[v] for k,v in IDS.items()}

page('JSON reference: scope and endpoint atlas',
 'Appendix starts here. The examples follow tech_summary.md, with current source taking precedence where that reference is older.',[
 b('How to read these specifications',notes='<b>Direction:</b> each box names the caller and recipient, method and route. JSON blocks are example payloads; arrays/maps show representative entries, not a fixed number of records. Empty lists/maps mean empty containers, not omitted fields.<br/><br/><b>Types:</b> numbers are JSON numbers unless shown as strings. Nanosecond clock/interval values are generally decimal strings on network interfaces; legacy diagnostics, on-disk JSON and job counters can use integers. Preserve endpoint-specific types.<br/><br/><b>Optional versus null:</b> a missing update field commonly means leave unchanged. Null is allowed only where specified. Defaults and accepted alternatives are stated below the samples. Framework validation errors can put an array in detail; application errors can put a string or structured object there.<br/><br/><b>Colour:</b> red highlights specific scientific judgments or fixed experiment fields, one token at a time. Reward-site fields, protocol zone IDs such as feeder_2, reward pools, and boolean reward controls are protocol-generic and stay in the normal text color. A mixed line does not make its generic reward fields red. This is a dependency review, not a recommendation to rename archived evidence.<br/><br/><b>Coverage:</b> all explicit application JSON HTTP/WS routes for the requested services, their shared payloads, diagnostics, resource-to-device JSON, and principal archive/configuration documents. Reused payloads are referenced rather than copied for every alias. HTML, JPEG/MP4 and Parquet are identified but are not JSON schemas. Framework-generated /openapi.json and the /schema endpoints provide machine-readable detail.'),
 b('Where to find the appendix sections',lines=['Tracker: live pose, controls, recording and diagnostics','Controller: heading, lifecycle, targets, health and schema','GUI: route atlas, bootstrap, state, relay and HTTP adapters','BAS: state, commands, metrics, journal and analytics worker','Hub: registry, facts/history, intents, events and diagnostics','Sound and feeders: registration, command, health and state','Retrieval: atlas, catalog, playback, keypoints, annotations, exports','Archive/configuration: manifest, BAS export and protocol JSON'])
 ],[
 b('Tracker application routes',':8000; clients = controller, GUI, native panel',lines=route_lines([V/'server/routes_http.py',V/'server/routes_ws.py']),notes='POST/PATCH bodies use application/json. /stream is binary with a JSON header; /control is JSON text. HTTP GET query parameters are documented with the corresponding payload families.'),
 b('Controller application routes',':8002; clients = BAS and GUI',lines=['WS / (any WebSocket path accepted)','GET /healthz','GET /schema'],notes='This is a websockets server, not FastAPI. /healthz and /schema are handled before WebSocket upgrade. No extra diagnostics port or /metrics route is implemented.')
 ],'V/tech_summary.md; V/server/{routes_http,routes_ws}.py; V/clients/controller_api.py')

pose={'type':'pose','v':1,'frame_id':1234,'camera_id':'cam0','t_capture':1792058441.2,'infer_ms':11.2,'capture_mono_ns':'5123456789012','capture_utc_ns':'1792058441200000000','timestamp_source':'host_receive','recording':{k:REC[k] for k in ('active','experiment_id','recording_id','rel_ns')},'source':'camera','source_size':[1280,720],'coords':'normalized','keypoint_names':NAMES,'objects':[{'id':None,'score':0.91,'primary':True,'bbox':[0.40,0.35,0.60,0.65],'keypoints':[[0.55,0.44,0.9],[0.54,0.42,0.8],[0.56,0.42,0.8],[0.52,0.47,0.9],[0.49,0.52,0.95],[0.44,0.59,0.8],[0.48,0.49,0.8],[0.53,0.49,0.8]]}],'vis_min':0.25,'static_keypoints':POINTS,**THRESH,'arena_circle':{'x':0.5,'y':0.52,'r':0.44}}
frame={'type':'frame','v':1,'encoding':'jpeg','image_size':[960,540],'source_size':[1280,720]}
page('Video server: live pose and frame header',
 'L1 / G1. The tracker is S :8000. Controller opens /control; GUI opens /stream. Both are push-only tracker sockets.',[
 b('Pose observation: complete envelope','Tracker -> controller | WS /control',pose,notes='objects may be []; id is null in this implementation. keypoints follow keypoint_names order; each element is [x,y,confidence]. source is camera or file. recording is null when inactive. A slow client skips frames; there is no replay queue.')
 ],[
 b('Frame header: difference from pose envelope','Tracker -> GUI | WS /stream binary header',frame,notes='This block shows ONLY the changed/added fields. Every other pose-envelope field at left is retained except infer_ms, which is removed. Thus the complete header still contains clocks, recording, object poses, keypoint_names, geometry and fixed thresholds.<br/><br/>Wire framing: 4-byte unsigned big-endian header_len, UTF-8 JSON header bytes, then JPEG bytes. image_size is the transmitted JPEG size; source_size is the analysed source size. Normalized coordinates apply to both. arena_circle.r is normalized by frame width only.<br/><br/>static_keypoints and feeder_radius_px are omitted when no feeder set is published. delta_angle and wall_margin_px are omitted without an adopted protocol. arena_circle is omitted until available. timestamp_source is host_receive or synthetic_replay.')
 ],'V/server/capture_loop.py; routes_ws.py; static_points.py; shared/skeleton.py')

page('Video server: control, geometry and identity',
 'HTTP JSON request/response families. Named judging thresholds come from the adopted protocol; the geometry write cannot override them.',[
 b('Source/detector/update body','Client -> tracker | POST /config',{'mode':'file','video_path':'/media/example.mp4','video_loop':True,'video_realtime':True,'yolo_conf':0.3,'vis_min':0.25,'upload_to_s3':False},notes='All fields optional. mode = camera/file/idle. yolo_conf and vis_min must be in [0,1]. Changing source/video/detector or upload settings during recording is refused; vis_min can change live. Source selection takes effect immediately and is not persisted. upload_to_s3 is handled as an allowed extra field in the current route.'),
 b('Geometry edit and current document','PUT /static_keypoints -> same shape as GET',{'points':POINTS,'circle':{'x':0.5,'y':0.52,'r':0.44},'pixels_per_cm':9.6},notes='Partial body; points=[] clears points, circle=null removes circle, pixels_per_cm=null forgets scale. settings is accepted as a legacy model field but any nonempty settings write gets 409. Names are reserved feeder_1..feeder_9; max 9; no duplicate names; coordinates [0,1]. Radius (0,2]; scale [0.01,10000].'),
 b('Identity update','PUT /identity',IDS,notes='All four fields optional; at least one effective field required. Omission leaves other IDs unchanged. IDs are validated atomically; changing identity is refused while recording. The selected protocol is adopted at this boundary.')
 ],[
 b('Geometry read document','Tracker -> client | GET /static_keypoints',{'source_key':'camera:cam0','source_size':[1280,720],'points':POINTS,'circle':{'x':0.5,'y':0.52,'r':0.44},'pixels_per_cm':9.6,'updated_utc':'2026-10-15T10:00:00+00:00','feeder_radius_px':90.0,'published':True,'settings_in_force':THRESH},notes='Optional mismatch and owner_warning strings are present only when relevant. source_key/source_size can be null while idle. Threshold values can be null without a protocol.'),
 b('Identity read / accepted write','GET /identity; PUT adds changed',{'ids':IDS,'source':{k:'http' for k in IDS},'prefix':'experiment_data/arena_1/openfield/KK3','next_experiment_id':EXP,'changed':list(IDS)},notes='changed is write-only response metadata. source values are default/env/http. IDs are 1..64 safe characters, starting alphanumeric. experiment_id is assigned by the server, not an identity update field.'),
 b('Authored protocol lookup','GET /protocol?arena_id=&protocol_id=',{'source':'s3','found':True,'protocol':{'thresholds':{'delta_correct_angle_deg':20,'feeder_radius_approach_px':90,'wall_margin_px':40}},'thresholds':{'delta_correct_angle_deg':20,'feeder_radius_approach_px':90,'wall_margin_px':40},'reason':'','faults':[],'where':'example/protocol_metadata.json'},notes='protocol above is a reduced example, not the whole authored document. Missing documents use found=false, protocol=null and reason. GET /protocol/catalog?arena_id=&refresh=1 returns source, arena_id, arenas, protocols, where, protocols_reason, reason.')
 ],'V/server/routes_http.py; static_points.py; protocol_state.py; recorder/protocols.py')

session={'experiment_id':EXP,'recording_id':RID,'identity':{**IDS,'experiment_id':EXP,'archive_prefix':PREFIX},'name':'experiment-example','subject_id':'KK3','notes':'','camera_id':'cam0','source_mode':'camera','timestamp_source':'host_receive','capture_status':'RECORDING','status_detail':'','started_utc_ns':'1792058400000000000','started_utc':'2026-10-15T10:00:00+00:00','started_mono_ns':'5082256789012','duration_ns':'41200000000','duration_s':41.2,'frames_seen':1236,'first_frame_id':1,'last_frame_id':1236,'last_rel_ns':'41200000000'}
page('Video server: config, recording and diagnostics',
 'Read responses use the current source model. Shared dynamic diagnostics are specified by field inventory, not invented measurement values.',[
 b('Config response','GET /config; response to POST /config',{'model':MODEL,'source':{'mode':'camera','video_path':'','video_loop':True,'video_realtime':True},'camera':{'config':{'focus':0,'brightness':128,'autofocus':0},'actual':{},'live':True,'path':'/app/config/camera.json'},'detection':{'yolo_conf':0.25,'boot_yolo_conf':0.25,'vis_min':0.25,'boot_vis_min':0.25},'archive':{'upload_to_s3':False,'boot_upload_to_s3':False,'store_configured':True,'recorder_id':'rig-a','bucket':'example-archive','uploading':False},'geometry':{'requested':{'width':1280,'height':720,'fps':30},'actual':{'width':1280,'height':720,'fps':30}},'boot_env':{'SOURCE_MODE':'camera','VIDEO_PATH':'','CAM_WIDTH':1280,'CAM_HEIGHT':720,'CAM_FPS':30,'CAM_DEVICE':'0','YOLO_CONF':0.25,'VIS_MIN':0.25},'capture':CAP,'recording':False,'modes':['camera','file','idle'],'video_dir_container':'/media'},notes='camera.actual and model details depend on device/model state. Camera focus/brightness/autofocus are driven by camera.json, not POST /config.'),
 b('Health / retry / reset','GET /healthz; POST /model/reload; POST /metrics/reset',{'frame_id':1234,'has_data':True,'model':MODEL,'capture':CAP,'recording':True,'fps':30.0},notes='Model reload returns 202 with model state (loading) only after a previous model error; 409 while recording or when unavailable. Metrics reset returns its route confirmation and resets capture meters, not experiment state.')
 ],[
 b('Recording session object','POST /recording/start; current/last in GET /recording/status',session,notes='Start body is optional {name,subject_id,notes}, each nullable string. GET status envelope: {recording:bool,current:Session|null,last:Session|null,capture:object,recorder:object,fps:number}. Stop returns the final Session plus recorder, archive {dir,manifest}, complete and archive_queued. capture_status = RECORDING/STOPPED/INTERRUPTED. No protocol, source, measured scale or usable encoder means start is refused.'),
 b('Publication and metrics contracts',lines=['GET /metrics -> capture, model, recorder, recording, source, storage, archive, pipeline','capture: fps + timing distributions/counters from metrics.snapshot()','storage: dir, sink, ownership, session_id, encoder, model_hash, nominal_fps','pipeline: model_name, infer_device, gpu, yolo_conf, width, height, nominal_fps, stream','gpu: requested:boolean, active:boolean|null, device, requested_device','GET /archive/status -> uploads_enabled, bucket, prefix, archive_on_stop, publisher, backlog, recent','GET /archive/latest -> recording_id, archive_status, last_error or detail','GET /archive/known -> checked:boolean, exists:boolean, prefix, reason','POST /archive/sync -> queued_before:int, queued:int, uploads_enabled:boolean'],notes='Publisher status, recorder queue/part counters and capture timings are open diagnostic structures computed by their own components. Archive states: PENDING, UPLOADING, COMPLETE, INCOMPLETE, FAILED, LOCAL_ONLY. Unreachable storage is reported as an error; checked=false does not mean absent.')
 ],'V/server/routes_http.py; session.py; metrics.py; recorder/recorder.py; s3_routines/publish.py')

heading={'type':'heading','v':11,'seq':57,'sent_utc_ns':'1792058441223456789','window_ms':100.2,'frames':3,'detected_frames':3,'judged_frames':2,'at_target_reward_frames':1,'neck_heading_frames':0,'detected_ratio':1.0,'judged_ratio':0.6667,'at_target_reward_site_ratio':0.3333,'nose_fallback_ratio':0.0,'target_from_neck_ratio':0.0,'first_frame_id':1234,'last_frame_id':1236,'capture_utc_ns_first':'1792058441123456789','capture_utc_ns_last':'1792058441190123456','recording':REC,'averaged_keypoints':{'nose':{'x':701.2,'y':288.0,'frames':3},'back':{'x':642.8,'y':318.5,'frames':3}},'at_reward_site':'feeder_3','target_distance_px':214.7,'dist_to_wall_px':96.3,'near_wall':False,'wall_margin_px':40.0,'source_size':[1280,720],'arena_circle':{'x':640,'y':374.4,'r':563.2},'feeders':{'feeder_2':{'x':1008.6,'y':562.3}},'angle':141.2,'angle_consistency':0.998,'target_reward_site':'feeder_2','target_changed':False,'target_angle':150.7,'angle_diff':-9.4,'diff_consistency':0.995,'delta_angle':20.0,'decision':'CORRECT'}
page('Controller: heading, recording and target JSON',
 'L2 / G2. BAS is a client of the controller and can issue set_target. GUI subscribes to heading/recording; its relay does not set targets.',[
 b('Heading window: complete current field set','Controller -> clients | WS :8002/',heading,notes='v=11 in current code (tech_summary.md still shows v=10 in its example). Angles are compass bearings in degrees, 0 up, clockwise positive. Positions are source pixels. decision includes NO PROTOCOL in addition to CORRECT/INCORRECT/AT_REWARD_SITE/null. Null means unknown or an undecidable window; an empty window still publishes.')
 ],[
 b('Recording lifecycle','Controller -> clients | on connect and start/stop',{'type':'recording','v':1,'sent_utc_ns':'1792058441200000000',**REC},notes='On stop, active=false, rel_ns=null, with prior run metadata retained. Initial no-recording state uses empty strings/identity={} and null rel_ns. This message is separate from heading and is emitted immediately, not on the window grid.'),
 b('Set target and success result','Client -> controller; controller -> originating client',{'type':'set_target','reward_site':'feeder_2'},notes='reward_site is an explicit zone ID such as feeder_2, or null. Success: {type:"set_target_result",ok:true,target_reward_site:"feeder_2",known:true}. known=false means valid number but no current point. Errors return type=set_target_result, ok=false, detail:string; no socket close. No experimental target command is accepted on the tracker stream sockets.'),
 b('Health object and self-description','GET /healthz; GET /schema',lines=['health: service, status, detail, uptime_s, versions, upstream, api, target_reward_site, recording','versions: {heading:11,recording:1}','upstream: {url,connected,frames,last_frame_age_s,last_error}','api: {port,clients,publish_ms,published,last_publish_age_s}','status: ok | degraded; health always HTTP 200','schema_document: {service, websocket, versions, sends, accepts, ...}'],notes='Exact schema_document top-level fields are source-generated below in the machine-description notes. /schema carries separate sends/accepts schemas; use it to verify message versions and enums. BAS HeadingWindow currently constrains decision to CORRECT/INCORRECT/AT_REWARD_SITE/null, so a NO PROTOCOL message can fail BAS validation.')
 ],'V/clients/controller_api.py; E/services/state_server_behavior_analyzer/app/controller_link/{models,client}.py')

gui_routes=route_lines([E/'services/gui_web/app/gui_app/main.py'])
page('GUI: JSON route atlas and command guards',
 'Canonical GUI is services/gui_web. Current source includes local/remote mode, hub history and Hardware gateway; bounded hub WS event relay is still disabled.',[
 b('All explicitly declared GUI routes',':8003 native; :8000 inside GUI image',lines=gui_routes[:len(gui_routes)//2],notes='GET / and /hardware return HTML. /ws/frames sends binary video after a JSON handshake. /ws/heading carries JSON heading, recording and status.'),
 b('Required mutation headers','Browser -> GUI on POST/PUT/DELETE',{'X-GUI-Instance-ID':'gui-uuid-from-bootstrap','X-GUI-Target-Generation':'3'},notes='This block documents HTTP headers, not a body. Missing headers -> 428; malformed generation -> 422; stale generation/instance -> 409. These prerequisites are GUI-only. GET /bootstrap is read first. Client refreshes do not retry uncertain mutations.')
 ],[
 b('All explicitly declared GUI routes (continued)',lines=gui_routes[len(gui_routes)//2:]),
 b('Allowed narrow gateway routes',lines=['GET /hub-api/healthz','GET /hub-api/v1/rig','GET /hub-api/v1/registry','GET /hub-api/v1/services/status','GET /hub-api/v1/events?limit=80','GET /hub-api/v1/archive/status','POST /hub-api/v1/intent','GET /api/{name:path}: only the tracker READABLE allowlist'],notes='Tracker reads allow config, metrics, healthz, identity, static_keypoints, recording/status, archive/status, archive/latest, archive/known. Specialized /api/protocol and catalog adapters preserve query strings. Hub registration/event ingestion/arbitrary URLs/resource commands are not proxied. /ws/hub is advertised in bootstrap routes but is not an implemented route while features.hub_events=false.')
 ],'E/services/gui_web/app/gui_app/{main,runtime,transactions,tracker_client,hub_client}.py; README.md')

selection={'mode':'remote','selected':True,'host':'rig.example','server_url':'ws://rig.example:8000','controller_url':'http://rig.example:8002','has_controller':True,'editable':True,'gui_instance_id':'gui-uuid','target_generation':3,'connection_hash':'sha256-example','remembered_host':'rig.example','persistence_error':''}
facts={'v':1,'rig_id':'rig-a','label':'Experiment rig A','hub_instance_id':'hub-uuid','identity_available':True,'error':None}
bootstrap={'v':1,'mode':'remote','selected':True,'host':'rig.example','remembered_host':'rig.example','gui_instance_id':'gui-uuid','target_generation':3,'connection_hash':'sha256-example','hub_rig_facts':facts,'history_status':{'available':True,'stale':False,'error':''},'links':{'bas_ui':'http://rig.example:8994/','archive_ui':'http://rig.example:8001/'},'features':{'target_editable':True,'experiment_controls':True,'hub_events':False},'display':{'vis_min':0.25,'wall_margin_px':40},'routes':{'state':'/state','schema':'/schema','ui_ws':'/ws','frames_ws':'/ws/frames','heading_ws':'/ws/heading','stats':'/stats','rig':'/api/rig','tracker_api_base':'/api','hub_api_base':'/hub-api','hub_events_ws':'/ws/hub','hardware_page':'/hardware'}}
guistate={'service':'gui_web','config':{'vis_min':0.25,'wall_margin_px':40},'upstream':{'url':'ws://rig.example:8000/stream','connected':True,'connected_since':1792058400.0,'last_error':'','frames':1234},'frame':{'frame_id':1234,'image_size':[960,540],'source_size':[1280,720],'vis_min':0.25,'recording':True,'source':'camera','objects':1},'viewers':1,'selection':selection}
page('GUI: bootstrap and public state',
 'Bootstrap and state are GUI-owned JSON, not tracker state or hub coordination. All browser viewers share the selected target generation.',[
 b('Bootstrap document','GUI -> browser | GET /bootstrap',bootstrap,notes='mode is local or remote and cannot change during lifespan. hub_rig_facts may be null because facts refresh is asynchronous. In remote setup selected=false, experiment controls are disabled and no experiment connections start. Links are browser navigation URLs, not GUI BAS/archive data subscriptions.')
 ],[
 b('Public GUI state','GET /state; initial and updated WS /ws state',guistate,notes='Frame state is a summary: objects is a count, not a detection array. Missing frames use frame_id=-1, sizes=null, source="". /schema returns the Pydantic State JSON Schema; runtime public state adds current selection data.'),
 b('State notification and external event','GET /notify; browser -> WS /ws',{'prompt':'notify'},notes='GET /notify replies {status:"ok"} and queues current public state. Event model permits message, prompt, upstream, frame and viewers; prompt=notify requests notification. This is not an alternate recording or hardware command API. Frame ACK/pause belongs on /ws/frames.')
 ],'E/services/gui_web/app/gui_app/{main,environment,runtime,state_manager}.py')

page('GUI: selection, relay and adapter JSON',
 'All mutating API bodies below require current GUI instance/generation headers. Shared tracker/hub payloads keep their original shapes.',[
 b('Rig selection','GET /api/rig; PUT /api/rig',selection,notes='PUT body is only {host:"rig.example"}; extra fields forbidden. Response extends this document with notes plus controller_ok/hub_ok; selecting same host returns unchanged=true. Local mode refuses target editing. Invalid host, active recording/finalization, stale context or failed candidate tracker causes a refusal.'),
 b('Frame relay handshake / client credit','GUI -> browser then browser -> GUI | WS /ws/frames',{'viewer':1,'ack_timeout':0.5},notes='After this text message, binary frame packets are relayed unchanged from tracker. Client messages: {ack:1234}, {paused:true}, {paused:false}. Invalid ACK JSON is ignored. With no selected rig the server sends {type:"status",status:"awaiting_rig"} and closes 1000.'),
 b('Heading relay status','GUI -> browser | WS /ws/heading',{'type':'status','configured':True,'connected':True,'messages':57,'last_error':'','url':'ws://rig.example:8002/'},notes='heading and recording messages are passed through unchanged; this GUI status message is additive. It does not carry a target-setting command.'),
 b('Relay stats','GET /stats',{'published':1234,'frame_id':1234,'viewers':[{'id':1,'sent':615,'ack_timeouts':0,'acks':615,'silent_for':0.01,'outstanding':1234,'last_ack':1234,'paused':False,'pauses':0}]})
 ],[
 b('HTTP adapter request bodies',lines=['POST /api/recording/start and /stop: no authored JSON body; forwards {}','PUT /api/upload_to_s3: {value:boolean}','PUT /api/static_keypoints: {points?,circle?,pixels_per_cm?,settings?}','PUT /api/identity: {arena_id?,protocol_id?,rat_id?,operator_id?}','POST /hub-api/v1/intent: {capability,action,selector?,params?,run_id?,deadline_ms?}'],notes='Only explicit routes in the GUI atlas exist; no arbitrary tracker writes. PUT /api/identity returns tracker response plus history_status; successful normalized IDs are notified to hub history. Error after tracker acceptance does not undo/retry tracker write.'),
 b('Hub history adapter','GET /api/identity/history; DELETE /api/identity/history/{field}?value=',HISTORY,notes='Same plain four-array shape as hub. On failure: HTTP 503 with detail={history_status:{available,stale,error},history:cachedObject|null}. Tracker identity response adds history_status. History is stored at hub, not GUI.'),
 b('Projected services / controller health','GET /api/services?feeders=2,3; GET /api/controller',{'configured':True,'url':'http://rig.example:8980','services':[{'name':'feeder_2','status':'ready','note':''}],'error':'','stale':False,'sample_age_s':0.1,'checked_utc_ns':'1792058441200000000','observed_utc_ns':'1792058441300000000','gui_cache_age_s':0.0},notes='Service rows: hub, behavior_analyzer, sound, feeder_N. Status = ready/unhealthy/down/unknown. /api/controller envelope is {configured,reachable,url,http_status,health,error}; health is the controller health document or null. Hub gateway returns upstream JSON/status with cache-age metadata for status.')
 ],'E/services/gui_web/app/gui_app/{main,relay,heading,runtime,history_client,hub_client,services}.py')

basstate={'type':'behavior_analysis','v':1,'status':'live_preview','error':None,'controller_connected':True,'published_utc_ns':'1792058441223456789','experiment_id':EXP,'recording_id':RID,'archive_prefix':PREFIX,'started_utc_ns':REC['started_utc_ns'],'identity':IDS,'session_id':'s-0001','seq':57,'first_frame_id':1234,'last_frame_id':1236,'capture_utc_ns_first':'1792058441123456789','capture_utc_ns_last':'1792058441190123456','window_ms':100.2,'target_reward_site':'feeder_2','at_reward_site':None,'state':'CORRECT','metrics':{'back_px':[642.8,318.5],'orientation_heading_deg':141.2,'target_heading_deg':150.7,'orientation_target_diff_deg':-9.4,'motion_heading_deg':145,'motion_speed_px_s':22,'motion_target_diff_deg':-5.7,'orientation_motion_diff_deg':-3.8,'near_wall':False,'target_distance_px':214.7,'transient_left_s':0,'stalled_ms':0},'stimulus_recommendation':STIM,'reward_recommendation':REWARD,'reasons':[]}
page('behavior_analyser: state and control JSON',
 'H1. Hub initiates the BAS WS /ws subscription. The first response is {message:"subscribed"}, then current state and later snapshots.',[
 b('Behavior state: complete typed field set','GET /state; BAS -> clients on WS /ws',basstate,notes='All run/window/metric members declared Optional may be null; state and error may be null. ErrorInfo = {code,detail,ts_utc_ns}, all strings. Existing statuses include idle, live_preview, running, stopped and error states. Specific state labels/reasons are BAS classification output. No hardware execution acknowledgement is consumed on this interface.')
 ],[
 b('BAS external command','Client -> BAS | WS /ws',{'prompt':'start','experiment_id':EXP,'reward_pool':['feeder_2','feeder_3','feeder_4'],'initial_target':'feeder_2'},notes='Event requires prompt:string; other fields optional. Implemented prompts start and stop. start can set experiment_id/reward_pool and manual running status; initial_target is declared but not applied in react_to_external_event. BAS later derives pool from controller feeders. A manual command here does not start tracker recording.'),
 b('BAS route set',lines=route_lines([E/'services/state_server_behavior_analyzer/app/main.py']),notes='/ returns HTML when assets exist, otherwise a small API-link JSON. /schema is State.model_json_schema(); /notify replies {status:"ok"} and broadcasts {message:"notify_once"}.'),
 b('BAS configuration file','app/config.json (loaded at startup)',json.loads((E/'services/state_server_behavior_analyzer/app/config.json').read_text()),notes='Environment overrides controller URL/reconnect/idle timeout, pool and stall duration. This is BAS-owned experimental policy/configuration, not an interchangeable generic command message. Keys shown are the checked-in file, not a claim about live deployment values.')
 ],'E/services/state_server_behavior_analyzer/app/{main,environment,config.json,controller_link/models.py}')

page('BAS: diagnostics, journal and analytics JSON',
 'The analytics worker reads JSONL on disk. Hub also reads that journal and completed analysis JSON through a shared BAS data mount.',[
 b('Health document','GET :8994/healthz',{'status':'live_preview','controller_connected':True,'state_controller_connected':True,'experiment_status':'live_preview','last_window_age_ms':30.0,'messages_received':57,'bas_build_id':'source-build-id','reward_pool':['feeder_2','feeder_3','feeder_4'],'stall_time_ms':600.0}),
 b('BAS metric fields','GET :8994/metrics',lines=['windows_processed, recording_started, recording_stopped, recording_broken','seq_gap, seq_regression, set_target_sent, set_target_retry','set_target_ack_timeout, set_target_ack_ok, set_target_ack_failed','target_update_failed, invalid_events, state_counts, no_heading_count','no_heading_ratio, latency, controller_link, journal_dropped, subscribers_ws','latency.{receive_ms,compute_ms,publish_ms}: {p50_ms,p95_ms,max_ms,n}','controller_link: connections_opened, reconnects, messages_received, json_parse_errors,','  invalid_heading, invalid_recording, invalid_set_target_result, unknown_messages'],notes='Counters are integers, ratios/timings numeric, unset timing statistics null, state_counts is a map from BAS state name to count. /schema describes State, not this diagnostics document.'),
 b('Analytics worker state','GET :8993/state',{'status':'running','processed_records':57,'written_files':0,'last_written_path':None,'last_error':None,'checkpoint_offset':1024},notes='/schema returns AnalyticsState JSON Schema. /healthz returns status,last_error,processed_records,written_files. No worker WebSocket or hardware command API.')
 ],[
 b('Journal record envelope','BAS -> local events.jsonl; one JSON object per line',{'type':'sample','recording_id':RID,'payload':basstate},notes='Allowed types: recording_start, recording_meta, recording_stop, recording_broken, session_start, session_end, sample, set_target_sent, set_target_result, arena_layout. payload is an arbitrary object whose shape depends on type; recording_id can be null. Samples preserve BAS state; lifecycle payloads carry run IDs, timestamps and archive context.'),
 b('Analysis export envelope','Analytics -> behavior_analysis/analysis_*.json',{'bas_version':'0.1.0','recording_id':RID,'experiment_id':EXP,'identity':IDS,'started_utc_ns':REC['started_utc_ns'],'time_base':'rel_ns','complete':True,'session_status':'complete','session_id':RID,'samples':[],'arena_layout':{},'archive_prefix':PREFIX,'session_metrics':[],'experiment_summary':{},'artifacts':[]},notes='samples entries use the full BAS sample above. arena_layout is optional. session_metrics/experiment_summary contain policy-specific state/feeder/reward/stimulus aggregates. artifacts lists relative Parquet paths. Broken exports append _broken, add last_rel_ns/broken_reason, and never claim complete=true. Worker checkpoint is {offset:<journal byte offset>} as defined by worker persistence.')
 ],'E/services/state_server_behavior_analyzer/app/{environment,journal/records,analytics_main,analytics/worker}.py')

soundreg={'service_id':'resource-sound','instance_id':'resource-sound-instance','capabilities':[{'name':'stimulus.play','selectors':['channel']}],'command_url':'http://resource-sound:8971','health_url':'http://resource-sound:8971/healthz','physical':{'kind':'speaker','playback':'paplay'},'meta':{}}
feedreg={'service_id':'resource-feeder-2','instance_id':'resource-feeder-2-instance','capabilities':[{'name':'reward.dispense','selectors':['reward_site']}],'command_url':'http://resource-feeder-2:8972','health_url':'http://resource-feeder-2:8972/healthz','physical':{'base_url':'http://192.168.2.252','mock':False},'meta':{'reward_site_env':'feeder_2'}}
hubroutes=route_lines([E/'services/control_hub/app/main.py'])
page('control_hub: registry, facts and history',
 'Hub listens on :8980. Resource services register as clients; GUI reads facts/history/status and forwards approved manual intents.',[
 b('All explicitly declared hub routes',lines=hubroutes,notes='/ and /ui/hardware return HTML, not JSON. /ui/hardware?presentation=gui changes dashboard presentation only. /openapi.json is FastAPI generated.'),
 b('Rig identity facts','GET /v1/rig',facts,notes='rig_id/label may be null when identity_available=false; error explains failure. Configuration accepts {v:1,rig_id,label}, with identity persisted as configured. X-Hub-Instance-ID is returned; X-Hub-Rig-ID is present when identity is available.')
 ],[
 b('Service registration','Resource -> hub | POST /v1/register',feedreg,notes='Required: service_id,instance_id,capabilities,command_url. health_url optional/null; physical/meta default {}. CapabilityDecl requires name; selectors defaults []. Response {ok:true}, optionally warning:string for loopback URL. Sound registration uses the same shape (next resource page). Registry is in memory; resources re-register periodically.'),
 b('Registry / unregistration','GET /v1/registry; POST /v1/unregister',{'services':[],'bindings':{'stimulus.play':{'sound':'resource-sound'},'reward.dispense':{'2':'resource-feeder-2'}}},notes='services contains full ServiceRegistration objects. Unregister body {service_id:"resource-feeder-2"}, response {ok:true}. No expiry is implied by a registration.'),
 b('History JSON','GET/POST /v1/identity-history; DELETE /v1/identity-history/{field}',HISTORY,notes='POST accepts any subset of four nullable ID strings; extras forbidden, strict string validation. DELETE requires value query. Response always four arrays, newest first, de-duplicated, max 40 each. Bad field 404; bad value 422; corrupt/unavailable store 503. Store belongs to hub rig identity.')
 ],'E/services/control_hub/app/{main,models,rig_identity,history,registry}.py')

intent={'capability':'reward.dispense','action':'dispense','selector':{'reward_site':'feeder_2'},'params':{'volume_ul':50},'run_id':'s-0001','deadline_ms':3000}
command={'intent_id':'intent-uuid','action':'dispense','selector':{'reward_site':'feeder_2'},'params':{'volume_ul':50,'bas_trigger':{'seq':57,'state':'AT_FEEDER','provide_reward':True,'feeder':'feeder_2','reward_reason':'at_target_reward_site'}},'run_id':'s-0001'}
event={'ts_utc_ns':'1792058441200000000','kind':'intent_sent','recording_id':RID,'source':'bas','payload':{'intent_id':'intent-uuid','capability':'reward.dispense','action':'dispense','selector':{'reward_site':'feeder_2'},'params':command['params'],'run_id':'s-0001','source':'bas','recipient':'resource-feeder-2','archive_prefix':PREFIX,'started_utc_ns':REC['started_utc_ns'],'identity':IDS}}
page('control_hub: intents, commands and event JSON',
 'The hub translates BAS snapshots into current resource commands. The generic intent envelope is distinct from its protocol-specific selector/metadata.',[
 b('Manual intent request','Client -> hub | POST /v1/intent; GUI /hub-api/v1/intent',intent,notes='capability/action required. selector defaults {}; params defaults {}; run_id nullable; deadline_ms default 3000. Hub adds intent_id and source=api. GUI ManualIntent forbids extra fields; hub IntentRequest follows its Pydantic defaults. Request is routed by capability/binding.'),
 b('Command forwarded to resource','Hub -> registered command_url + /command',command,notes='This forwarded body omits capability/source/deadline_ms. All hardware CommandBody models require intent_id/action; selector/params default {}, run_id=null. BAS sound command instead sets action on/off, selector.channel=sound and params.bas_trigger={seq,state,sound_state}.'),
 b('Intent acknowledgement','Hub -> caller; also journalled as intent_ack',{'intent_id':'intent-uuid','status':'ok','service_id':'resource-feeder-2','detail':None},notes='status = ok/failed/timeout/no_recipient. service_id/detail nullable. Adapter {ok:false} maps to failed. Deadline is an HTTP timeout, not proof of physical non-execution.')
 ],[
 b('Run event envelope','Hub -> WS /ws; GET /v1/events; local hub journal',event,notes='WS replays up to 30 recent events then pushes new ones. GET /v1/events?limit=100 returns {events:[RunEvent,...]}, clamped 1..500. Event type is in kind, not type. kind examples: service_registered,intent_sent,intent_ack,run.recording_start,run.recording_stop,archive.uploaded. Payload varies by kind.'),
 b('External event ingestion','POST /v1/events',{'kind':'external_diagnostic','source':'external','recording_id':RID,'payload':{'note':'example'}},notes='kind required; source defaults external; recording_id nullable; payload defaults {}. Hub can enrich event context with current recording_id. Reply {ok:true}. This endpoint is not exposed through the GUI gateway.'),
 b('ACK event payload variant','RunEvent.kind = intent_ack',{'intent_id':'intent-uuid','status':'ok','service_id':'resource-feeder-2','detail':None,'capability':'reward.dispense','action':'dispense','source':'bas','recording_id':RID,'archive_prefix':PREFIX,'started_utc_ns':REC['started_utc_ns'],'identity':IDS},notes='These are journal/event payload fields; the plain IntentAck HTTP response above has only four fields. Execution results are not sent back to BAS by the current bridge.')
 ],'E/services/control_hub/app/{models,router,bas_bridge,main,recording_context}.py')

probe={'service_id':'resource-feeder-2','capabilities':feedreg['capabilities'],'command_url':feedreg['command_url'],'physical':feedreg['physical'],'meta':feedreg['meta'],'health_ok':True,'health':{'ok':True,'feeder':{'ok':True}},'state':{'last_dispense':None},'errors':[]}
page('control_hub: health and archive status JSON',
 'G3. Hub probes registered resources and samples their answers. GUI adds its own cache age; it does not independently probe physical devices.',[
 b('Hub service-status response','GET /v1/services/status; GUI gateway returns same + gui_cache_age_s',{'hub_ok':True,'bas_bridge_enabled':True,'bas_bridge_status':BRIDGE,'archive':ARCHIVE,'services':[probe],'checked_utc_ns':'1792058441200000000','stale':False,'sample_age_s':0.1,'observed_utc_ns':'1792058441300000000','cache_ttl_s':2.0},notes='services entries use ServiceProbe shape: health/state hold resource-owned JSON. Failed HTTP health/state is recorded in errors. Registrations do not expire. Cache is coalesced by registry revision/invalidation epoch. stale is metadata, not resource health.')
 ],[
 b('Hub health document','GET /healthz',{'ok':True,'services_registered':2,'bas_bridge':True,'bas_bridge_connected':True,'bas_bridge_status':BRIDGE,'archive':ARCHIVE,'hub_journal_dropped':0,'recording_context':{'recording_id':RID,'archive_prefix':PREFIX}},notes='ok=true describes hub process response, not every resource. bas_bridge_status repeats the same seven-field bridge snapshot. GUI projected rows use status metadata to distinguish unknown from down.'),
 b('Archive coordinator status','GET /v1/archive/status',ARCHIVE,notes='Same object appears under archive in health/service status. Null path/URI/error/last metadata means no such outcome yet. uploaded_count is coordinator progress. The archived merged document is JSON data in storage, not this diagnostics envelope.')
 ],'E/services/control_hub/app/{main,probe_cache,service_probe,bas_bridge,archive/coordinator}.py')

page('Hardware services: complete JSON interfaces',
 'Sound :8971 and each feeder :8972 share the command envelope but implement different actions/parameters. Every instance also calls hub registration.',[
 b('Sound registration','Sound -> hub | POST /v1/register',soundreg,notes='meta is omitted by the sound registration builder and defaults {} at hub. selectors/channel declares a hardware selector; playback reports the actual backend.'),
 b('Sound command and response','Hub -> sound | POST /command',{'intent_id':'sound-intent','action':'on','selector':{'channel':'sound'},'params':{'bas_trigger':{'seq':57,'state':'CORRECT','sound_state':'on'}},'run_id':'s-0001'},notes='Actions lowercased, accepted on/off. Success {ok:true,playing:true|false}; failure {ok:false,playing:false,detail:string}, unknown action {ok:false,detail:string}. Driver ignores selector/params for playback; protocol metadata is still transported.'),
 b('Sound state','GET /state',{'sound':{'state':'on'},'last_action':'on','playback_backend':'paplay','playback_error':None},notes='GET /healthz -> {ok:boolean,playing:boolean,playback_backend:string}; adds detail if last_error. last_action can be null before a command. Playback is local OS audio, not a JSON network call.')
 ],[
 b('Feeder registration and command','Registration shape: see hub page; POST /command body',{'intent_id':'feed-intent','action':'dispense','selector':{'reward_site':'feeder_2'},'params':{'down_ms':2000,'up_ms':500},'run_id':'s-0001'},notes='Only action=dispense accepted. down_ms/up_ms default from adapter environment; bridge supplies volume_ul=50 instead, which this adapter ignores. Success {ok:true}, mock {ok:true,mock:true}, failure/unsupported {ok:false,detail:string}. No calibration-backed volume execution is implemented.'),
 b('Feeder state and health','GET /state',{'last_dispense':{'intent_id':'feed-intent','slot':'2','down_ms':2000,'up_ms':500}},notes='last_dispense initially null; mock adds mock:true. /healthz -> {ok:true,feeder:<device status JSON>} or {ok:false,detail:string}; mock -> {ok:true,mode:"mock"}. Physical device status is passed through, not constrained by a service schema.'),
 b('Wi-Fi feeder HTTP contract','Adapter C -> physical device S',{'dir':-1,'duration':2000,'speed':500},notes='POST /api/move sends these fields as application/x-www-form-urlencoded (this block shows their logical shape, not JSON wire encoding). dir=-1 down/+1 up, speed default500; duration clamped100..300000ms. GET /api/status returns device JSON. {ok:false,error:string} is raised as driver failure. Other device response keys are hardware-owned.'),
 b('All routes for both adapters',lines=['GET /healthz','GET /state','POST /command','FastAPI /openapi.json; no adapter WebSocket'],notes='Registration is POST /v1/register to hub every 60s after success, retry backoff on failure. No resource-to-BAS/controller/tracker connection.')
 ],'E/services/resource_{sound_stimulus,syringe_feeder}/app/{main,hub_register,tone_player,feeder_client}.py')

retroutes=route_lines([V/'data_retrieval_api/app.py'])
page('Retrieval API: complete route atlas',
 'S :8001. All archive endpoints read local catalog/files and/or S3; none calls live experiment services.',[
 b('Routes (first half)',lines=retroutes[:len(retroutes)//2]),
 b('Selection and pagination queries',notes='<b>Experiment list:</b> limit 1..500 (default50), cursor, subject_id,recorder_id,arena_id,protocol_id,rat_id,date_from,date_to,retrievable_only.<br/><br/><b>Single recording:</b> recording_id and recorder_id; camera_id on parts/keypoints/annotations; analysis_run_id on keypoints. With duplicated readable recording IDs, recorder_id disambiguates.<br/><br/><b>Time windows:</b> keypoints/annotations use start_s=0,end_s=30 by default, seconds since capture t-zero. Half-open interval; default max120s/max20000 rows. Oversized results fail 422, never silently truncate.')
 ],[
 b('Routes (second half)',lines=retroutes[len(retroutes)//2:]),
 b('Errors, readiness and content type',notes='Application failures use {detail:string}: 404 missing; 409 publication state; 422 invalid/oversized interval; 503 unavailable archive (Retry-After:30); 500 inconsistent archive. FastAPI request validation uses detail:[...]. All mutating methods require Content-Type:application/json, including POST /catalog/sync even with empty {}.<br/><br/>/parts/{id}/video and /exports/{id}/files/{name} return file bytes; /playback returns a JSON URL descriptor. GET / serves the archive HTML UI. No retrieval WebSocket is implemented.')
 ],'V/data_retrieval_api/app.py; V/recorder/retrieval.py; tech_summary.md section 3')

recrow={'recording_id':RID,'experiment_id':EXP,'experiment_name':'Example','subject_id':'KK3','recorder_id':'rig-a',**IDS,'session_id':EXP,'session_key':'arena_1/openfield/KK3/'+EXP,'origin':'local','capture_status':'STOPPED','archive_status':'COMPLETE','published':True,'complete':True,'started_at':'2026-10-15T10:00:00+00:00','started_date':'2026-10-15','duration_ns':'60000000000','last_error':None,'retrievable':True,'reason':None,'marker':''}
run={'analysis_run_id':'live','model_name':'pose-model','conf_threshold':0.25,'keypoint_names':NAMES,'skeleton':[[0,1],[0,2],[1,3],[2,3],[3,4]],'skeleton_source':'recorded'}
part={'part_id':'part-uuid','part_index':0,'state':'LOCAL_READY','start_ns':'0','end_ns':'60000000000','frame_count':1800,'has_video':True,'size_bytes':'12000000','playback_sources':['bucket','local'],'presentation_offset_ns':'0','presentation_offset_applied':True,'timing_verified':True}
camera={'camera_id':'cam0','width':1280,'height':720,'nominal_fps':30,'coverage':{'start_ns':'0','end_ns':'60000000000'},'parts':[part],'kinds':{'video':True,'frames':True,'keypoints':['live']}}
page('Retrieval: catalog and recording JSON',
 'Catalog IDs and state are generic. The same recording can be stored locally and in the bucket; those are availability sources, not different recordings.',[
 b('Experiment listing','GET /api/v1/experiments',{'items':[{'experiment_id':EXP,'name':'Example','subject_id':'KK3','latest_started_at':'2026-10-15T10:00:00+00:00','recordings':1,'retrievable_recordings':1,'rigs':['rig-a'],'arena_id':'arena_1','protocol_id':'openfield','rat_id':'KK3','sessions':[EXP]}],'next_cursor':None},notes='cursor encodes latest_started_at|experiment_id, newest first. next_cursor null means no next page.'),
 b('Recording list row','recordings[] in catalog options and experiment detail',recrow,notes='Catalog options adds new:boolean and strips recording_pk/local_dir. Experiment detail retains recording_pk but strips local_dir. IDs missing from older recordings are empty strings; reason may explain unretrievability.'),
 b('Catalog cascade response','GET /api/v1/catalog/options',{'rigs':['rig-a'],'arenas':['arena_1'],'protocols':['openfield'],'rats':['KK3'],'dates':['2026-10-15'],'sessions':[],'recordings':[],'recording_count':1,'sync':{'latest':None,'last_success':None},'sync_running':False,'new_recordings':[]},notes='sessions[] entries are session summary objects produced by retrieval.options, not plain IDs. recordings[] uses the row above plus new. Filters cascade through rig/arena/protocol/rat/date/session_key. new_recordings contains [recorder_id,experiment_id,recording_id] triples.')
 ],[
 b('Selected recording detail','GET /api/v1/experiments/{experiment_id}/recording',{'cameras':[camera],'analysis_runs':[run],'gaps':{},'experiment_id':EXP,'experiment_name':'Example','subject_id':'KK3','recording_id':RID,'recorder_id':'rig-a','archive_status':'COMPLETE','capture_status':'STOPPED','complete':True,'published':True,'started_at':'2026-10-15T10:00:00+00:00','duration_ns':'60000000000','retrievable':True,'reason':None,'marker':'','last_error':None},notes='This endpoint can show an unretrievable recording with retrievable=false and reason. Unknown timing offset is null. GET /api/v1/experiments/{id} envelope instead is {experiment_id,name,subject_id,recordings:[row],published_recording:options|null,reason}; options has recording_pk,cameras,analysis_runs,gaps plus selected IDs/status/duration. Numeric/string presentation differs by endpoint and is kept in current code.')
 ],'V/data_retrieval_api/app.py; V/recorder/retrieval.py load_snapshot/options/recording_detail/recording_options')

keypts={'experiment_id':EXP,'recording_id':RID,'recorder_id':'rig-a','camera_id':'cam0','analysis_run_id':'live','keypoint_names':NAMES,'skeleton':run['skeleton'],'skeleton_source':'recorded','source_width':1280,'source_height':720,'start_ns':'0','end_ns':'30000000000','frames':[{'frame_id':'1234','part_id':'part-uuid','part_index':0,'experiment_time_s':1.2,'part_time_s':1.2,'capture_rel_ns':'1200000000','status':'detected','track_id':0,'x':[701.2,690.0,710.0,680.0,642.8,620.0,650.0,670.0],'y':[288.0,280.0,280.0,300.0,318.5,350.0,320.0,320.0],'confidence':[0.9,0.8,0.8,0.9,0.95,0.8,0.8,0.8],'valid':[True,True,True,True,True,True,True,True]}],'gaps':{'parts_without_data':[],'recording':{},'rows_without_video_mapping':0},'timing_unverified_parts':[],'chunks_read':1,'default_vis_min':0.25}
page('Retrieval: parts, playback and keypoints',
 'Time values are relative to capture start. The keypoint response uses source pixel arrays, not the normalized tracker observation shape.',[
 b('Parts listing','GET /api/v1/experiments/{id}/parts',{'experiment_id':EXP,'recording_id':RID,'recorder_id':'rig-a','camera_id':'cam0','parts':[{'part_id':'part-uuid','part_index':0,'start_ns':'0','end_ns':'60000000000','offset_s':0.0,'duration_s':60.0,'size_bytes':'12000000','playable':True,'playback_sources':['bucket','local'],'presentation_offset_ns':'0','presentation_offset_applied':True,'timing_verified':True}],'gaps':[]},notes='part_id is an opaque catalog identifier. Query selection uses recording_id,recorder_id,camera_id. gaps lists missing object/interval evidence.'),
 b('Playback descriptor','GET /api/v1/experiments/{id}/parts/{part_id}/playback',{'part_id':'part-uuid','part_index':0,'start_ns':'0','duration_s':60.0,'source':'bucket','url':'https://s3.example.invalid/signed-part-url','expires_at':'2026-10-15T10:15:00+00:00'},notes='For local playback source=local, expires_at=null, URL is relative /api/v1/experiments/.../parts/.../video?recording_id=...&recorder_id=.... Video route returns MP4 bytes, supports Range/206/416. Browser fetches signed bucket video directly; credentials stay in API.')
 ],[
 b('Keypoint window','GET /api/v1/experiments/{id}/keypoints',keypts,notes='Each frames[] row is one frame/track candidate from archived Parquet. x/y/confidence/valid arrays follow keypoint_names; x/y can contain null for missing coordinates. track_id is per-frame ranking, not guaranteed persistent identity. Rows without video mapping are counted and not drawable. skeleton_source = recorded/current_model_definition/none.')
 ],'V/data_retrieval_api/app.py; V/recorder/retrieval.py keypoints_window / part_for_playback')

annotations={'recording_id':RID,'camera_id':'cam0','source_width':1280,'source_height':720,'frames':[{'frame_id':'1234','part_id':'part-uuid','part_time_s':1.2,'capture_rel_ns':'1200000000','behavior_seq':57}],'samples':[{'seq':57,'first_frame_id':'1234','last_frame_id':'1236','rel_ns':'1200000000','capture_utc_ns_first':'1792058441123456789','capture_utc_ns_last':'1792058441190123456','trial_id':'s-0001','state':'CORRECT','target_reward_site':'feeder_2','stimulus_recommendation':STIM,'reward_recommendation':REWARD}],'annotations':{'arena':{'source_width':1280,'source_height':720,'zones':[{'name':'feeder_2','x':256,'y':432,'radius_px':90,'radius_source':'recording manifest'}],'circle':{'x':640,'y':374.4,'r':563.2}},'behavior_status':'ready','message':'','geometry_warning':None,'behavior_diagnostics':{}}}
exportreq={'experiment_id':EXP,'recording_id':RID,'recorder_id':'rig-a','camera_id':'cam0','analysis_run_id':'live','from_ns':'0','to_ns':'30000000000','kinds':['video','keypoints'],'format':'parquet','video_mode':'merged','controller_overlay':True,'keypoints_overlay':True}
page('Retrieval: annotation JSON and export requests',
 'A5. Archive annotations retain BAS-specific fields, so the playback annotation response is red even though retrieval has no live BAS connection.',[
 b('Annotation window','GET /api/v1/experiments/{id}/annotations',annotations,notes='Arena geometry below is an example; exact geometry keys/diagnostic keys follow annotations reader. samples are de-duplicated by seq and frames point to behavior_seq. Frame/sample matching uses saved IDs and capture times. Missing behavior archive does not remove video/keypoints.')
 ],[
 b('Export request: complete model','POST /exports/estimate and POST /exports',exportreq,notes='Only experiment_id required. Optional IDs and from_ns/to_ns default null. from_ns/to_ns accept decimal string or integer. kinds defaults [keypoints], valid video/frames/keypoints. format = parquet/csv. HTTP video_mode defaults merged; parts is also accepted. Both overlay flags default false and require kinds containing video plus merged mode. Omitted run/camera/recording is resolved or refused if ambiguous.'),
 b('Estimate response','POST /exports/estimate',{'estimate':'2 objects, 12 MB','objects_total':2,'bytes_total':'12000000','objects_local':1,'bytes_local':'6000000','objects_bucket':1,'bytes_bucket':'6000000','by_kind':{'video':{'objects':1,'bytes':'11000000'},'keypoints':{'objects':1,'bytes':'1000000'}},'missing':[],'window':{'from_ns':'0','to_ns':'30000000000'},'path':'/app/exports/example','host_path':'./exports/example'},notes='estimate is a human-readable string produced by describe_estimate. Counts are integers; bytes in this response are decimal strings. Planning errors are returned synchronously before a job is created.')
 ],'V/recorder/annotations.py; V/data_retrieval_api/app.py ExportRequest, annotations, estimate_export')

sync={'sync_id':1,'state':'OK','trigger':'api','started_at':'2026-10-15T10:00:00+00:00','finished_at':'2026-10-15T10:00:05+00:00','pointers':1,'added':1,'known':0,'added_recordings':[['rig-a',EXP,RID]],'errors':[],'error':None}
job={'export_id':'job-uuid','state':'queued','created_at':'2026-10-15T10:00:00+00:00','finished_at':None,'selection':exportreq,'objects_done':0,'objects_total':2,'bytes_done':0,'bytes_total':12000000,'estimate':'2 objects, 12 MB','path':'/app/exports/example','host_path':'./exports/example','resumed':0,'error':None,'status':None,'phase':'queued'}
page('Retrieval: jobs, catalog sync and health JSON',
 'Long-running jobs stay in API process memory. Export files live on disk and outlive a process restart.',[
 b('Export job status','POST /exports -> 202; GET /exports/{export_id}',job,notes='state queued/running/done/failed; phase is detailed export progress. status is an error HTTP code or null; files (relative file names) is added on success. Job bytes_done/bytes_total are integers here, unlike estimate string counters. GET /exports -> {exports:[Job,...]}, up to50 newest.'),
 b('Files listing','GET /exports/{export_id}/files',{'export_id':'job-uuid','files':[{'path':'video.mp4','size_bytes':12000000,'sha256':'example-hash','url':'/exports/job-uuid/files/video.mp4'}]},notes='File entries are read from export.json; export.json itself is added to listing. /files/{name:path} returns bytes only for declared files and refuses arbitrary paths.')
 ],[
 b('Catalog sync start/status','POST /catalog/sync -> 202; GET /catalog/sync',{'running':False,'running_sync_id':None,'latest':sync,'last_success':sync},notes='Start body {}; reply {sync_id:1,started:true}, or started=false when reusing active sync. Same latest/last_success shape appears in catalog options. Sync state values are defined by catalog constants; error details are retained. No S3 configuration -> 503.'),
 b('Liveness and readiness','GET /health/live; GET /health/ready',{'ready':True,'catalog':{'ok':True},'archive':{'ok':True,'bucket':'example-archive'}},notes='/health/live -> {status:"ok"}. Readiness HTTP status follows catalog accessibility (200/503); archive failure is reported separately. No bucket: archive={ok:null,note:"no bucket configured"}; failures add error. Archive checks are cached30s.'),
 b('HTTP JSON error variants','Application error; framework validation error',{'detail':'recording is not published'},notes='Framework 422 detail can be [{type,loc,msg,input,...}]. Retrieval responds 415 to non-application/json mutations. Missing/expired in-memory job IDs return404 even when old export files remain on disk.')
 ],'V/data_retrieval_api/app.py Service / create_app; V/recorder/catalog.py sync_doc / sync_status')

manifest={'schema':'recording-manifest/v1','experiment_id':EXP,'recording_id':RID,'camera':{'camera_id':'cam0','width':1280,'height':720,'nominal_fps':30},'arena':{'source_size':[1280,720],'feeder_radius_px':90,'circle':{'x':0.5,'y':0.52,'r':0.44},'circle_px':{'x':640,'y':374.4,'r':563.2},'static_keypoints':[{'name':'feeder_2','x':0.2,'y':0.6,'x_px':256,'y_px':432}],'settings':THRESH},'protocol_snapshot':{'thresholds':{'delta_correct_angle_deg':20,'feeder_radius_approach_px':90,'wall_margin_px':40}}}
page('Archive and configuration: stored JSON contracts',
 'Stored JSON is evidence/configuration, not an extra RPC. Envelope summaries below identify extension points; authoritative complete builders are cited.',[
 b('Tracker manifest: selected relevant sections','Recorder -> local manifest.json -> S3',manifest,notes='This is a section illustration, not a complete manifest. Full manifest also includes schema/version, identity, recording state/timing, analysis/model provenance, objects/files with hashes, video parts, chunks, gaps and drop/validation counters. Exact current top-level field inventory is printed on the following source-derived pages. protocol_snapshot can be null; geometry reflects the recorded scene, not later edits.'),
 b('Hub merged behavior export additions','control_hub archive assembler -> analysis JSON',{'hardware_timeline':[],'environment_events':[],'experiment_summary':{'hardware_summary':{'dispense_intents_sent':0,'dispense_ack_ok':0,'dispense_ack_failed':0,'dispense_ack_timeout':0,'sound_on_intents_sent':0,'sound_off_intents_sent':0}},'archive_export':{'merged_by':'control_hub','hub_events_included':0,'format_version':1}},notes='These fields extend the analytics export; original BAS samples/session_metrics are preserved. hardware_timeline holds intent_sent/intent_ack RunEvents. environment_events holds remaining matched events. Hardware acknowledgements are operational evidence, not BAS scientific outcome labels.')
 ],[
 b('Shared abstract protocol JSON','S3 protocol_metadata.json; tracker reads and GUI displays',notes='Existing areas include camera_params; environment_params.zones; services_params; thresholds; stimulus_params; reward_params. Zone declarations can reference threshold IDs via margin_param. These are generic abstract areas under the scalability boundary; reserving specific threshold/feeder names in consumers is the coupling.<br/><br/>Current mapping: thresholds.delta_correct_angle_deg -> delta_angle; feeder_radius_approach_px -> feeder_radius_px; wall_margin_px -> wall_margin_px. Snapshot is adopted at startup/identity change and pinned during a recording. This is not the proposed frame_analysis or set_analysis_context contract.'),
 b('Hub binding configuration','control_hub/app/config.json',json.loads((E/'services/control_hub/app/config.json').read_text()),notes='Current registry branches on stimulus.play and reward.dispense; bindings resolve channel=sound and reward_site string. Falling back to first capability match is current behavior, not generic binding-policy design.'),
 b('Other persisted JSON',lines=['Tracker: camera.json; per-source arena/static_keypoints.json','GUI: gui_data/remote_rig.json -> {host:string}; no authoritative ID history','Hub: rig_identity.json -> {v:1,rig_id,label}; <rig_id>/identity_history.json -> four arrays','BAS: events.jsonl; checkpoint JSON; analysis_*.json','Hub: events.jsonl; archive checkpoint; merged local/S3 behavior export','Retrieval: export.json with selection/files/hash metadata; catalogs are SQLite'],notes='Runtime/deployment .env files and secrets are not part of this document. Examples use invented IDs/URLs, not active credentials.')
 ],'V/recorder/{manifest,export,protocols}.py; E/services/control_hub/app/archive/assembler.py; services_scalability.md')

# Preserve exact source-declared request/response model fields and route signatures.
# These tables supplement examples without importing apps or touching devices/storage.
MODEL_FILES = [
 ('Tracker',V/'server/routes_http.py'),
 ('Controller input at BAS',E/'services/state_server_behavior_analyzer/app/controller_link/models.py'),
 ('GUI',E/'services/gui_web/app/gui_app/main.py'),
 ('GUI state',E/'services/gui_web/app/gui_app/environment.py'),
 ('BAS',E/'services/state_server_behavior_analyzer/app/environment.py'),
 ('BAS analytics',E/'services/state_server_behavior_analyzer/app/analytics_main.py'),
 ('Hub',E/'services/control_hub/app/models.py'),
 ('Hub facts',E/'services/control_hub/app/rig_identity.py'),
 ('Hub history',E/'services/control_hub/app/history.py'),
 ('Sound',E/'services/resource_sound_stimulus/app/main.py'),
 ('Feeder',E/'services/resource_syringe_feeder/app/main.py'),
 ('Retrieval',V/'data_retrieval_api/app.py'),
]

# Corrections intentionally kept next to the source-derived field inventory:
# the example documents are illustrative instances, not new endpoint contracts.
sync['state']='ok'
annotations['annotations']['behavior_status']='available'
annotations['annotations']['message']='Behavior labels describe recorded frame windows.'
annotations['annotations']['arena']['wall_margin_px']=40.0
annotations['annotations']['behavior_diagnostics']={'empty_window_count':0,'empty_windows':[]}
basstate['state']='ORIENTED_TO_TARGET'
guistate['selection']={k:selection[k] for k in ('mode','selected','host','gui_instance_id','target_generation')}
command['params']['bas_trigger']['state']='AT_REWARD_SITE'
manifest.pop('schema',None)
manifest.pop('experiment_id',None)
manifest.pop('recording_id',None)
manifest.pop('protocol_snapshot',None)
manifest['schema_version']=2
manifest['experiment']={'experiment_id':EXP,'name':'Example','subject_id':'KK3','notes':''}
manifest['recording']={'recording_id':RID,'capture_status':'STOPPED','archive_status':'PENDING','complete':True}
for pg in PAGES:
    for block in pg['left']+pg['right']:
        block['notes']=block['notes'].replace('upload_to_s3 is handled as an allowed extra field in the current route.','upload_to_s3 is a declared nullable boolean in SourceConfig.')
        block['notes']=block['notes'].replace('POST/PATCH bodies use application/json.','Write bodies use application/json.')
        block['notes']=block['notes'].replace('Exact current top-level field inventory is printed on the following source-derived pages. protocol_snapshot can be null; geometry reflects the recorded scene, not later edits.','The pinned authored protocol is retained in the journal/session metadata path; protocol_snapshot is not a top-level manifest field. Geometry reflects the recorded scene, not later edits.')
        block['notes']=block['notes'].replace('successfully normalized IDs','successfully normalized IDs')
        block['notes']=block['notes'].replace('PUT /api/identity returns tracker response plus history_status;', 'PUT /api/identity returns tracker response plus history on success, or history_status on history failure;')
        block['notes']=block['notes'].replace('Tracker identity response adds history_status.', 'Tracker identity response adds history when remembered, or history_status when history is unavailable.')
        if block['title']=='Health object and self-description':
            block['lines'][-1]='schema_document: {$schema,title,versions,transport,sends,accepts}'
            block['notes']=block['notes'].replace('Exact schema_document top-level fields are source-generated below in the machine-description notes. ','')
        if block['title']=='Publication and metrics contracts':
            block['lines'][3]='pipeline: model_name, infer_device, gpu, yolo_conf, width, height, nominal_fps, gui_frame_width, gui_jpeg_quality, gui_max_fps'
        if block['title']=='Health / retry / reset':
            block['notes']=block['notes'].replace('Metrics reset returns its route confirmation and resets capture meters, not experiment state.','Metrics reset returns {ok:true,capture:<CaptureMetrics>} and resets only capture meters.')
        if block['title']=='State notification and external event':
            block['data']['prompt']='refresh'
            block['notes']=block['notes'].replace('prompt=notify requests notification.','prompt=refresh requests a fresh snapshot.')

duration={'n':10,'p50':11.2,'p95':13.0,'max':14.0,'mean':11.5,'count':1000}
capture_metrics={'fps':30.0,'fps_window_s':5.0,'frames_total':1234,'fps_since_start':29.9,'uptime_s':41.2,**{k:duration for k in ('infer_ms','submit_frame_ms','submit_result_ms','jpeg_ms','loop_ms','read_ms','resize_ms','pack_ms','send_control_ms','send_stream_ms')},'since_reset_s':41.2,'frames_since_reset':1234,'fps_since_reset':29.9}
queue={'bytes':0,'max_bytes':134217728,'items':0,'fill_pct':0.0,'accepted':1234,'rejected':0,'peak_bytes':2764800,'peak_items':1}
page('Tracker diagnostics: nested object contracts',
 'Field/type descriptions complete the open diagnostics sections used by /metrics, /recording/status and /archive/status.',[
 b('CaptureMetrics field specification','Field-type map, not a wire sample',{'fps':'number','fps_window_s':'number','frames_total':'integer','fps_since_start':'number','uptime_s':'number','infer_ms':'Duration','submit_frame_ms':'Duration','submit_result_ms':'Duration','jpeg_ms':'Duration','loop_ms':'Duration','read_ms':'Duration','resize_ms':'Duration','pack_ms':'Duration','send_control_ms':'Duration','send_stream_ms':'Duration','since_reset_s':'number','frames_since_reset':'integer','fps_since_reset':'number'},notes='Duration = the object below. Reset changes count/mean measurement window. capture in POST /metrics/reset uses this same object.'),
 b('Duration histogram and queue snapshot','Shared diagnostic JSON',{'duration':duration,'queue':queue},notes='duration fields are n,p50,p95,max,mean,count. Unmeasured distributions use n=0,count=0 and null timings. queue is an illustrative size/counter state; frame/results recorder queues each add sunk:int to this shape.')
 ],[
 b('Recorder status field specification','Field-type map, not a wire sample',{'running':'boolean','sink':'string','dir':'string|null','fatal':'string|null','complete':'boolean','frames':'Queue plus sunk:integer','results':'Queue plus sunk:integer','bytes_sunk':'integer','detection_counts':'map<string,integer>','parts':{'open':'integer|null','ready':'integer','failed':'integer','pending_finalize':'integer'},'missing_result':'integer','encode_ms':'Duration','finalize_ms':'Duration','manifest':'manifest-write summary|null'},notes='Manifest-write summary includes path,sha256,size_bytes,complete,parts,objects,gaps,dir, and optional session summary. /recording/stop archive is the final recorder summary, not a new manifest schema.'),
 b('Publisher and backlog','GET /archive/status nested objects',{'publisher':{'enabled':True,'queued':0,'running':True,'fatal':None,'last':None},'backlog':{'recordings_pending':0,'oldest_pending_utc':None,'objects_failed':0,'last_errors':[]}},notes='Publisher last is the most recent publish outcome, or null. recent holds up to10 catalog recording summaries. /archive/known queries arena_id/protocol_id; /archive/sync queues pending local recordings.')
 ],'V/server/metrics.py; V/recorder/{queues,recorder,catalog}.py; V/s3_routines/publish.py')

demo=json.loads((V/'demo_protocols/open_field/angle_navigation/protocol_metadata.json').read_text())
demo['description']='DEMO reference protocol; not an active deployment setting.'
page('Authored protocol and session metadata JSON',
 'The protocol specimen is the repository demo. Values are examples; JSON structure is retained from its current source file.',[
 b('Authored abstract protocol','demo_protocols/open_field/angle_navigation/protocol_metadata.json',demo,notes='entity = static/reward/stimulus; shape = circle/point/external. margin_type = concentric_inner/concentric_outer when margin_param is declared. Threshold references must resolve. quantity determines generated instance IDs; external shapes do not require image positions. This file is read as input, not authored by the recorder.')
 ],[
 b('Session metadata document','<experiment_id>_metadata.json',{'experiment_id':EXP,'rat_id':'KK3','protocol_id':'openfield','arena_id':'arena_1','operator':'ab','tracking_params':{'yolo_model_path':'pose-model','yolo_conf':0.25,'yolo_vis_min':0.25,'primary_conf_margin':0.1,'pixels_per_cm':9.6},'zone_positions':[{'id':'feeder_2','center':[256,432]}],'recordings':[RID]},notes='zone_positions gives each placed instance in source pixels; circle zones also carry radius. Declared but unplaced zones are omitted and mismatch is reported separately. This per-session file grows recordings. Rat metadata is {id:string,date_of_birth:string|null}. Authored protocol is preserved separately and compared, not overwritten.'),
 b('Retrieval export.json field specification','Typed field map, not a wire sample',{'schema_version':'integer','selection':'resolved ExportRequest + from/to display strings','time_axis':'string','coverage':{'start_ns':'ns-string','end_ns':'ns-string'},'recording':'selected archive identity/status/gaps + duration_ns:string','camera':'camera descriptor','analysis':'analysis-run descriptor|null','parts_without_data':'array','video_timing':{'note':'string','parts':'map<part_index,timing descriptor>'},'sources':'array<object_key,kind,...>','bytes_transferred':'integer','files':'array<path,kind,sha256,size_bytes,other format metadata>'},notes='Source objects and file metadata preserve hashes and part selection. Merged video starts at zero and omits gaps; capture-relative time remains the table axis. Both overlay flags and video_mode are saved in selection.')
 ],'V/demo_protocols/open_field/angle_navigation/protocol_metadata.json; V/recorder/{metadata,export}.py')

def inherited_model_names(root):
    names={'BaseModel','FrozenModel'}
    changed=True
    while changed:
        changed=False
        for n in ast.walk(root):
            if isinstance(n,ast.ClassDef) and n.name not in names and any(ast.unparse(x) in names for x in n.bases):
                names.add(n.name);changed=True
    return names

def model_blocks():
    blocks=[]
    for svc,path in MODEL_FILES:
        root=ast.parse(path.read_text(encoding='utf-8-sig'))
        names=inherited_model_names(root)
        for n in ast.walk(root):
            if not isinstance(n,ast.ClassDef): continue
            if n.name not in names: continue
            fields=['inherits: '+', '.join(ast.unparse(x) for x in n.bases)]
            for f in n.body:
                if isinstance(f,ast.AnnAssign) and isinstance(f.target,ast.Name):
                    value=ast.unparse(f.value) if f.value else 'REQUIRED'
                    if value.startswith('Field('):
                        value=re.sub(r',?\s*description=(\x27[^\x27]*\x27|\"[^\"]*\")','',value)
                    fields.append(f'{f.target.id}: {ast.unparse(f.annotation)} = {value}')
                elif isinstance(f,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='model_config' for t in f.targets):
                    fields.append('model_config = '+ast.unparse(f.value))
            blocks.append(b(f'{svc}: {n.name}',str(path.relative_to(V if path.is_relative_to(V) else E)).replace('\\','/'),lines=fields))
    return blocks

MODEL_BLOCKS=model_blocks()

# Append dynamically paginated field dictionaries, keeping every typed model covered.
def compact(value,indent=0,width=98,force=False):
    one=json.dumps(value,ensure_ascii=True,separators=(', ', ': '),allow_nan=False)
    if len(one)+indent<=width and not force: return [' '*indent+one]
    if isinstance(value,dict):
        lines=[' '*indent+'{']
        for i,(key,v) in enumerate(value.items()):
            prefix=' '*(indent+2)+json.dumps(key)+': '
            inner=compact(v,0,width-len(prefix))
            if len(inner)==1:
                lines.append(prefix+inner[0]+(',' if i<len(value)-1 else ''))
            else:
                child=compact(v,indent+2,width,force=True)
                lines.append(prefix+child[0].lstrip())
                lines.extend(child[1:-1]);lines.append(child[-1]+(',' if i<len(value)-1 else ''))
        return lines+[' '*indent+'}']
    if isinstance(value,list):
        lines=[' '*indent+'[']
        for i,v in enumerate(value):
            inner=compact(v,indent+2,width)
            inner[-1]+=',' if i<len(value)-1 else ''
            lines.extend(inner)
        return lines+[' '*indent+']']
    return [' '*indent+one]

def finish_layout(env):
    """Estimate/render identical sizes, split reference columns if necessary."""
    global PAGES
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph
    from reportlab.pdfbase import pdfmetrics
    cw=(env['W']-100)/2
    font=8.6;leading=10.8
    def prep(block):
        code=compact(block['data'],width=99) if block['data'] is not None else []
        if '_code_lines' in block:code=block['_code_lines']
        if block['lines'] is not None:
            code=[]
            for line in block['lines']:
                code.extend(textwrap.wrap(line,100,subsequent_indent='  ',break_long_words=False,break_on_hyphens=False) or [''])
        for ln in code:
            if pdfmetrics.stringWidth(ln,'Consolas',font)>cw-30:
                raise ValueError('Too wide: '+block['title']+' '+ln)
        note=block['notes']
        style=ParagraphStyle('n',fontName='Arial',fontSize=9.1,leading=11.5,textColor=env['MUTED'])
        p=Paragraph(note,style) if note else None
        nh=p.wrap(cw-30,800)[1] if p else 0
        eh=24 if len(block['endpoint'])>78 else 13
        ht=33+(eh if block['endpoint'] else 0)+len(code)*leading+nh+(7 if code and note else 0)+10
        return code,p,nh,ht,eh
    def pack(blocks):
        cols=[];col=[];used=0
        expanded=[]
        for block in blocks:
            pr=prep(block)
            if pr[3]>640:
                raw=pr[0]
                if not raw:raise ValueError('Notes too tall: '+block['title'])
                chunks=[raw[i:i+40] for i in range(0,len(raw),40)]
                for i,chunk in enumerate(chunks):
                    copy={**block,'data':None,'lines':None,'_code_lines':chunk,
                          'title':block['title']+f' [{i+1}/{len(chunks)}]',
                          'notes':block['notes'] if i==len(chunks)-1 else 'JSON/field list continues in the next numbered panel.'}
                    expanded.append(copy)
            else: expanded.append(block)
        for block in expanded:
            pr=prep(block);ht=pr[3]
            # Split exceptionally long code while keeping the exact printed field inventory.
            if ht>640:
                raise ValueError('Block too tall '+block['title']+' '+str(ht))
            if used+ht>640:
                cols.append(col);col=[];used=0
            col.append((block,pr));used+=ht+13
        if col:cols.append(col)
        return cols
    planned=[]
    for pg in PAGES:
        cols=pack(pg['left']+pg['right'])
        for i in range(0,len(cols),2):
            planned.append((pg,cols[i],cols[i+1] if i+1<len(cols) else [],i//2))
    cols=pack(MODEL_BLOCKS)
    for i in range(0,len(cols),2):
        pg=dict(title='Exact typed field dictionary',subtitle='Python type/default notation, not JSON. REQUIRED = no default; Optional/None permits null. Inherited fields are defined by the named base model. Route validators add constraints.',sources='Current source AST: tracker, GUI, BAS, hub, sound, feeder, retrieval; no application imports or live connections.')
        planned.append((pg,cols[i],cols[i+1] if i+1<len(cols) else [],i//2))
    toc=[]
    for label,prefix in [('Protocol coordination','Protocol coordination:'),('Tracker','Video server:'),('Controller','Controller:'),('GUI','GUI:'),('BAS','behavior_analyser:'),('BAS diagnostics / analytics','BAS:'),('Control hub','control_hub:'),('Hardware adapters','Hardware services:'),('Retrieval API','Retrieval'),('Stored JSON and extra diagnostics',('Archive and configuration:','Tracker diagnostics:','Authored protocol')) ,('Exact type / default dictionary','Exact typed')]:
        nums=[i+7 for i,p in enumerate(planned) if p[0]['title'].startswith(prefix)]
        if nums:toc.append(label+' - pages '+str(min(nums))+('..'+str(max(nums)) if max(nums)!=min(nums) else ''))
    for col in planned[0][1:3]:
        for i,(block,pr) in enumerate(col):
            if block['title']=='Where to find the appendix sections':
                block['lines']=toc
                col[i]=(block,prep(block))
    return planned,prep

# Red marks specific scientific semantics, never generic reward IDs/booleans.
# Match tokens rather than entire JSON lines: compact objects can mix both.
SPECIFIC_FIELD = re.compile(
    r'(?<![\w])(?:stimulus_recommendation|feeders|feeder_radius_px|delta_angle|'
    r'decision|correct_reason|sound_state|reward_reason|bas_trigger\.state)(?![\w])')


def semantic_runs(line):
    """Yield (text, is_experiment_specific) while preserving the exact line."""
    offset = 0
    for match in SPECIFIC_FIELD.finditer(line):
        if match.start() > offset:
            yield line[offset:match.start()], False
        yield match.group(), True
        offset = match.end()
    if offset < len(line):
        yield line[offset:], False


def render(env,planned):
    C=env['C'];W,H=env['W'],env['H'];cw=(W-100)/2
    # Generic reward fields and zone IDs remain in the normal text colour.
    for pg,left,right,cont in planned:
        title=pg['title']+(' (continued)' if cont else '')
        env['header'](title,pg['subtitle'])
        for x,col in [(40,left),(60+cw,right)]:
            t=137
            for block,pr in col:
                code,p,nh,ht,eh=pr
                env['box'](x,t,cw,ht,env['white'],env['RULE'])
                env['txt'](x+15,t+12,block['title'],11.2,bold=True)
                yy=t+30
                if block['endpoint']:
                    env['para'](x+15,yy,cw-30,block['endpoint'].replace('&','&amp;').replace('<','&lt;'),8.6,env['BLUE'],leading=11)
                    yy+=eh+3
                for line in code:
                    C.setFont('Consolas',8.6)
                    xx = x + 15
                    for segment, specific in semantic_runs(line):
                        C.setFillColor(env['RED'] if specific else env['INK'])
                        C.drawString(xx,H-yy-7,segment)
                        xx += env['pdfmetrics'].stringWidth(segment,'Consolas',8.6)
                    yy+=10.8
                if p:
                    if code:yy+=7
                    p.drawOn(C,x+15,H-yy-nh)
                    yy+=nh
                assert yy<t+ht-5,(block['title'],yy,t+ht)
                t+=ht+13
        env['footer'](pg['sources'])
