from pathlib import Path
import math
import html
from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor, white
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph
from reportlab.lib.styles import ParagraphStyle
import service_json_appendix as appendix
import current_protocol_contracts

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'output/pdf/experiment_service_connections.pdf'
OUT.parent.mkdir(parents=True, exist_ok=True)
for name, file in [('Arial', 'arial.ttf'), ('Arial-Bold', 'arialbd.ttf'), ('Arial-Italic', 'ariali.ttf')]:
    pdfmetrics.registerFont(TTFont(name, 'C:/Windows/Fonts/' + file))
pdfmetrics.registerFont(TTFont('Consolas', 'C:/Windows/Fonts/consola.ttf'))
W, H = 1190.55, 841.89  # A3 landscape: vector artwork, comfortable at 100% zoom
INK = HexColor('#172C40')
BLUE = HexColor('#286783')
RED = HexColor('#B32F3D')
MUTED = HexColor('#586B7B')
PALE = HexColor('#EDF3F7')
RULE = HexColor('#D7E1E8')
LIGHTRED = HexColor('#FBF0F1')
C = canvas.Canvas(str(OUT), pagesize=(W, H))
C.setTitle('Experiment services - connections and JSON API specifications')
C.setAuthor('MSU experiment architecture / source inspection')
page_no = 0

def txt(x, t, text, size=11, color=INK, bold=False, align='left'):
    C.setFont('Arial-Bold' if bold else 'Arial', size)
    C.setFillColor(color)
    {'left': C.drawString, 'center': C.drawCentredString, 'right': C.drawRightString}[align](x, H-t-size*.8, text)

def para(x, t, width, text, size=11, color=INK, bold=False, leading=None):
    s = ParagraphStyle('p', fontName='Arial-Bold' if bold else 'Arial', fontSize=size,
                       leading=leading or size*1.35, textColor=color, spaceAfter=0)
    p = Paragraph(text, s)
    pw, ph = p.wrap(width, H)
    p.drawOn(C, x, H-t-ph)
    return ph

def box(x,t,w,h,fill=white,stroke=RULE,r=9):
    C.setFillColor(fill); C.setStrokeColor(stroke); C.setLineWidth(.8)
    C.roundRect(x,H-t-h,w,h,r,fill=1,stroke=1)

def node(x,t,w,title,sub,tag=None,h=72):
    box(x,t,w,h,PALE,BLUE)
    txt(x+13,t+13,title,12.5,bold=True)
    para(x+13,t+35,w-26,html.escape(sub).replace('\n','<br/>'),9.5,MUTED)
    if tag: txt(x+w-10,t+12,tag,8,BLUE,align='right')

def arrow(points,red=False,both=False,dashed=False,width=1.65):
    color=RED if red else BLUE
    C.setStrokeColor(color); C.setFillColor(color); C.setLineWidth(width)
    C.setDash(5,3) if dashed else C.setDash()
    p=C.beginPath(); p.moveTo(points[0][0],H-points[0][1])
    for x,t in points[1:]: p.lineTo(x,H-t)
    C.drawPath(p)
    C.setDash()
    def head(a,b):
        dx,dy=b[0]-a[0],b[1]-a[1]; norm=math.hypot(dx,dy); ux,uy=dx/norm,dy/norm
        bx,by=b[0]-ux*7,b[1]-uy*7
        p=C.beginPath();p.moveTo(b[0],H-b[1]);p.lineTo(bx-uy*3.4,H-(by+ux*3.4));p.lineTo(bx+uy*3.4,H-(by-ux*3.4));p.close()
        C.drawPath(p,fill=1,stroke=0)
    head(points[-2],points[-1])
    if both: head(points[1],points[0])

def semantic_txt(cx, t, line, size=9.1, base=BLUE):
    """Center a label and color only its experiment-specific field tokens."""
    x = cx - pdfmetrics.stringWidth(line, 'Arial', size) / 2
    for segment, specific in appendix.semantic_runs(line):
        txt(x, t, segment, size, RED if specific else base)
        x += pdfmetrics.stringWidth(segment, 'Arial', size)


def caption(cx,t,lines,red=True,size=9.1):
    # Caption background makes crossing lines unambiguous; all notes sit above arrows.
    width=max(pdfmetrics.stringWidth(s,'Arial',size) for s in lines)+12
    hh=len(lines)*12+4
    C.setFillColor(white); C.rect(cx-width/2,H-t-hh,width,hh,fill=1,stroke=0)
    for i,line in enumerate(lines):
        if red: semantic_txt(cx,t+i*12,line,size)
        else: txt(cx,t+i*12,line,size,BLUE,align='center')

def header(title,subtitle):
    global page_no
    page_no += 1
    C.bookmarkPage('page'+str(page_no))
    C.addOutlineEntry(title,'page'+str(page_no),level=0,closed=False)
    C.setFillColor(INK); C.rect(0,H-11,W,11,fill=1,stroke=0)
    txt(40,31,'EXPERIMENT SERVICE CONNECTIONS',9.5,BLUE,bold=True)
    txt(40,54,title,25,bold=True)
    para(40,91,W-80,subtitle,11,MUTED)

def footer(sources):
    C.setStrokeColor(RULE); C.setLineWidth(.7);C.line(40,52,W-40,52)
    txt(40,H-42,sources,8,MUTED)
    txt(W-40,H-42,f'16 Oct 2026  |  {page_no} / {TOTAL_PAGES}',8,MUTED,align='right')
    C.showPage()

def tag(x,t,text,color=BLUE):
    txt(x,t,text,9,color,bold=True)

def flow_card(x,t,w,h,code,title,left,right,flows,note='',sources=''):
    box(x,t,w,h)
    tag(x+16,t+13,code)
    txt(x+52,t+11,title,13,bold=True)
    # Endpoint names identify sender/receiver. Each arrow describes actual payload direction.
    txt(x+18,t+39,left,10,bold=True)
    txt(x+w-18,t+39,right,10,bold=True,align='right')
    yy=t+64
    for direction, red, keylines, label in flows:
        for line in keylines:
            if red: semantic_txt(x+w/2,yy,line)
            else: txt(x+w/2,yy,line,9.1,BLUE,align='center')
            yy+=12
        line_y=yy+4
        a,b=x+22,x+w-22
        if direction=='left': a,b=b,a
        arrow([(a,line_y),(b,line_y)],red=red,both=direction=='both')
        txt(x+w/2,line_y+8,label,8.7,MUTED,align='center')
        yy=line_y+34
    if note:
        yy+=2
        used=para(x+18,yy,w-36,note,10,MUTED)
        yy+=used
    if sources: txt(x+18,t+h-20,sources,8,BLUE)
    assert yy < t+h-25, (code, yy, t+h-25)

current_protocol_contracts.update(appendix)
PLANNED, _ = appendix.finish_layout(globals())
TOTAL_PAGES = 6 + len(PLANNED)
def page_number():
    return page_no

# ----------------------------------------------------------------------- 1
header('Live observations and execution',
       'Implemented paths in videoserver_mwe and msu-neuro-experiment-server. This is a code snapshot, not a live deployment probe or the proposed scalability redesign.')
arrow([(42,139),(85,139)],red=True);txt(95,133,'Red: specific scientific judgments / fixed experiment fields',9.4)
arrow([(580,139),(623,139)]);txt(633,133,'Blue: generic transport / lifecycle / reward fields and zone IDs',9.4)
txt(42,158,'Arrowheads = application data or request direction. C = connection initiator; S = listening service. Replies do not make a client a server.',9,MUTED)

node(270,193,168,'GUI web','S :8003\nC to tracker, controller, hub')
node(40,370,150,'Video server','Tracker / capture\nS :8000; archive S3 client')
node(270,370,150,'Controller','C to tracker\nS :8002')
node(500,370,150,'behavior_analyser','BAS: C to controller\nS :8994')
node(730,370,150,'control_hub','C to tracker/controller/BAS\nS :8980; protocol store client')
node(990,281,160,'Sound service','S :8971; C to hub\nresource_sound_stimulus')
node(990,465,160,'Feeder services','S :8972 inside each\nC to hub / Wi-Fi device')

arrow([(190,406),(270,406)])
caption(230,321,['L1  /control','thresholds, zones','config_revision'],red=False)
arrow([(420,406),(500,406)],red=True,both=True)
caption(460,321,['L2  heading / set_target','target_reward_site, at_reward_site','reward_site, decision'])
arrow([(650,406),(730,406)],red=True)
caption(690,321,['H1  BAS /ws','stimulus_recommendation','reward_recommendation'])

arrow([(115,370),(115,229),(270,229)],both=True)
caption(137,184,['G1  /stream + HTTP','thresholds, zones','config_revision'],red=False)
arrow([(345,370),(345,265)])
caption(420,281,['G2  heading','target_reward_site, at_reward_site'])
arrow([(805,370),(805,229),(438,229)])
caption(627,196,['G3  status response: bas_bridge_status.last_reward_site'])
txt(625,244,'GUI initiates status/history/gateway HTTP calls',8.8,BLUE,align='center')

arrow([(880,406),(945,406),(945,317),(990,317)],red=True,both=True)
caption(1024,248,['H2  params.bas_trigger.state / sound_state'])
arrow([(880,418),(932,418),(932,501),(990,501)],both=True)
caption(1048,432,['H3  selector.reward_site','params.bas_trigger.provide_reward / feeder'],size=8.1)
para(750,466,162,'Resource registration travels back to hub. Probes and command replies travel both ways; see page 3 for separate paths.',9.4,MUTED)
para(40,556,1090,'<b>Configuration is a separate path (page 6):</b> the hub loads the selected protocol once and directly installs the same configuration in tracker, controller and BAS. GUI identity/protocol/start requests go to the hub. Live frame and heading relays remain in GUI.',10.5,BLUE)

box(40,613,1110,139,PALE,RULE)
node(58,649,178,'Archive storage','Local files + S3',h=63)
node(490,649,180,'Retrieval API','S :8001; storage client',h=63)
node(920,649,208,'Archive browser','HTTP client; direct S3 video',h=63)
arrow([(236,680),(490,680)],red=True,dashed=True)
caption(362,627,['A1-A4  saved BAS samples + manifest','target_reward_site, stimulus_recommendation, reward_recommendation'],size=8.4)
arrow([(670,680),(920,680)],red=True)
caption(795,627,['A5  annotations over HTTP','target_reward_site, reward_recommendation'],size=8.4)
txt(59,728,'Archive producer/consumer paths are expanded on page 4. Retrieval has no network connection to the live tracker, controller, BAS or hub.',10,bold=True)
footer('Sources: [S1]-[S9]; source index and service-role matrix on page 5. Dashed arrows = file/object data, not a direct service socket.')

# ----------------------------------------------------------------------- 2
header('Live observations, targets and GUI',
       'Field colors apply individually. Red arrows carry specific scientific results; generic reward IDs, boolean controls and recording envelopes remain generic on the same connection.')
gap=20; cw=(W-80-gap)/2
flow_card(40,137,cw,287,'L1','Tracker / controller','Video server (S :8000)','Controller (C)',[
 ('right',False,['Pose/timestamps + thresholds (open map), zones (normalized_image)',
                'config_revision; stable zone instance IDs'],
  'WS /control - per-frame pose JSON + geometry / threshold header'),
 ('both',False,['recording_id, experiment_id, active, rel_ns; identity, archive_prefix'],
  'Controller GET /recording/status on recording start + metadata response')],
 'Controller opens both connections. Hub installs its configuration directly. A matching frame revision gates use of that configuration; the existing judge still interprets known navigation thresholds internally.', '[S1], [S2], [S10]: frame headers, recording mirror and configuration')
flow_card(60+cw,137,cw,287,'L2','Controller / BAS','Controller (S :8002)','BAS (C)',[
 ('right',True,['v=12; target_reward_site, at_reward_site, at_target_reward_frames, at_target_reward_site_ratio',
                'thresholds, zones (source_pixels), config_revision; decision, correct_reason',
                'Command acknowledgement: type=set_target_result, target_reward_site'],
  'WS / - type=heading (windowed results); type=recording also sent'),
 ('left',False,['type=set_target, reward_site'],
  'BAS target command shares the same socket; acknowledgement flows right')],
 'BAS initiates the WebSocket. The current controller aggregates windows; per-frame frame_analysis and set_analysis_context are proposals, not implemented here.', '[S2] controller_api.py; [S5] controller_link/client.py and models.py')
flow_card(40,444,cw,314,'G1','GUI / tracker','Video server (S :8000)','GUI (C)',[
 ('right',False,['thresholds (open map), zones (normalized_image), config_revision',
                'Pose/timestamps, source dimensions and stream diagnostics'],
  'WS /stream - binary [header length + JSON header + JPEG]'),
 ('left',False,['points[].name = stable zone instance ID; circle; pixels_per_cm'],
  'HTTP PUT /static_keypoints; then GUI asks hub to prepare'),
 ('both',False,['Identity reads, recording stop/status, config, health and metrics'],
  'HTTP /identity (GET), /recording/stop|status, /config, etc.')],
 'GUI relays frame bytes unchanged. Identity writes, protocol lookup/catalog and recording start are routed through hub. Direct tracker identity writes are retired (409); tracker catalog is retired (410).', '[S1], [S3], [S10]: tracker diagnostics and hub-owned coordination')
flow_card(60+cw,444,cw,314,'G2','GUI / controller and browser','Controller (S :8002)','GUI (C)',[
 ('right',True,['target_reward_site, at_reward_site, decision; thresholds, zones, config_revision'],
  'WS / - heading + recording; GUI forwards to browser on /ws/heading'),
 ('left',False,['No experimental payload; health/schema diagnostics'],
  'HTTP GET /healthz (also selected-host health probes)')],
 '<b>Browser - GUI:</b> browser is C, GUI is S. /ws/frames and /ws/heading carry the same red fields above. HTTP /api/static_keypoints and /api/protocol expose geometry/thresholds. /api/services?feeders=... is feeder-specific. /ws and /state provide generic GUI state.<br/><br/>GUI does not send set_target through its controller subscription; BAS owns those current commands.', '[S3] gui_app/heading.py, relay.py, main.py; static/js')
footer('Canonical GUI: services/gui_web; videoserver_mwe/gui_web is the frozen fallback. Configuration diagram: page 6; JSON appendix: page 7.')

# ----------------------------------------------------------------------- 3
header('BAS recommendations, hub and hardware',
       'Hardware adapters are clients of hub registration and servers for hub commands. The hub is a WebSocket client of BAS, even though decisions flow from BAS to hub.')
flow_card(40,137,cw,274,'H1','BAS / control_hub','BAS (S :8994)','Hub bridge (C)',[
 ('right',True,['stimulus_recommendation.sound.state',
                'reward_recommendation.feed_now / feeder / reason; target_reward_site, at_reward_site'],
  'WS /ws - type=behavior_analysis snapshots')],
 'Bridge branches on these sound/reward fields, creates intents and injects <b>params.volume_ul = 50</b>. It uses state transitions/edge caches. There is no current hub-to-BAS application result message: acknowledgements are journalled by hub, not fed back over this subscription.<br/><br/>Registration/health polling is not how BAS connects: BAS opens a separate client socket to controller.', '[S4] bas_bridge.py; [S5] environment.py and main.py')
flow_card(60+cw,137,cw,274,'G3','GUI / hub status','GUI (C)','Hub (S :8980)',[
 ('right',False,['No feeder filter is forwarded; GUI asks for all registered services'],
  'HTTP GET /v1/services/status'),
 ('left',True,['bas_bridge_status.last_reward_site, last_sound_state',
               'services[].state.sound.state / last_dispense; meta.reward_site_env'],
  'Full hub status response; GUI maps fixed sound / feeder_N / BAS rows')],
 'GUI also reads hub facts/history/events, serves the Hardware gateway and forwards manual intents. Status/history use HTTP. /ws/hub is a bounded hub event relay (features.hub_events=true); event-log polling remains available.', '[S3] gui_app/{main,hub_client,history_client}.py; [S4] main.py')
flow_card(40,431,cw,327,'H2','Sound execution and registration','Hub (:8980)','Sound (:8971)',[
 ('right',True,['params.bas_trigger.state, params.bas_trigger.sound_state',
                'selector.channel = sound; action = on / off'],
  'Hub C -> sound S: HTTP POST /command; sound replies ok / playing / detail'),
 ('left',False,['service_id, capabilities, command_url, health_url, physical',
               'Capability value stimulus.play; selector declaration channel'],
  'Sound C -> hub S: HTTP POST /v1/register (periodic)')],
 'Generic probes: hub GET /healthz and /state. Sound uses a local audio backend (winsound, PulseAudio/PipeWire or ALSA); no BAS or tracker socket. Sound/channel values alone are hardware capability data; the BAS state metadata is why the command above is red.', '[S4] router.py; [S6] resource_sound_stimulus/app')
flow_card(60+cw,431,cw,327,'H3','Feeder execution and registration','Hub (:8980)','Feeder instance (:8972)',[
 ('right',True,['selector.reward_site; params.volume_ul = 50',
                'params.bas_trigger.state / provide_reward / feeder / reward_reason'],
  'Hub C -> feeder S: HTTP POST /command; feeder replies ok / detail'),
 ('left',False,['capabilities[].selectors = [reward_site]; meta.reward_site_env'],
  'Feeder C -> hub S: HTTP POST /v1/register (generic reward-site selector)')],
 'Generic probes: hub GET /healthz and /state. Hub hard-codes reward_site binding resolution. Driver executes <b>down_ms / up_ms</b> and ignores volume_ul. Feeder C -> Wi-Fi device S: GET /api/status; POST /api/move with dir, duration, speed (generic device actuation).', '[S4] registry.py / router.py; [S7] resource_syringe_feeder/app')
footer('Hub dashboard is a separate browser client: POST /v1/intent, GET /v1/services/status, WS /ws. Sound / feeder manual forms use the same selectors.')

# ----------------------------------------------------------------------- 4
header('Recording, archive assembly and retrieval',
       'Dashed arrows are on-disk or S3 object data, never implied live-service RPC. Red survives archival when the stored or returned payload still contains protocol-specific fields.')

# Three archive lanes with notes above each arrow, then the retrieval response lane.
node(40,183,165,'Video server','Recorder + publisher',h=63)
node(491,183,190,'Local archive / S3','MP4, Parquet, manifests',h=63)
node(972,183,178,'Retrieval API','Storage client; S :8001',h=63)
arrow([(205,215),(491,215)],red=True,dashed=True)
caption(348,151,['A1  arena.feeder_radius_px; arena.settings.delta_angle / wall_margin_px'],size=8.5)
arrow([(681,215),(972,215)],red=True,dashed=True)
caption(828,151,['A4  archived arena thresholds; samples[].target_reward_site',
                 'stimulus_recommendation, reward_recommendation'],size=8.5)

node(40,353,165,'BAS runtime','Writes events.jsonl',h=63)
node(491,353,190,'BAS analytics','Worker :8993; file consumer',h=63)
node(972,353,178,'control_hub','Archive coordinator',h=63)
arrow([(205,385),(491,385)],red=True,dashed=True)
caption(348,289,['A2  journal payload: target_reward_site, at_reward_site',
                 'stimulus_recommendation.{vest,neuro,sound}.state',
                 'reward_recommendation.feed_now / feeder / reason'],size=8.8)
arrow([(681,385),(972,385)],red=True,dashed=True)
caption(828,301,['A3  behavior_analysis/analysis_*.json',
                 'samples[].target_reward_site; stimulus_recommendation; reward_recommendation'],size=8.3)
arrow([(1061,353),(1061,270),(586,270),(586,246)],red=True,dashed=True)
caption(826,247,['Hub adds hardware_timeline + experiment_summary.hardware_summary'],size=8.5)
para(45,435,1110,'<b>A2/A3 file path:</b> BAS journal and analytics outputs are visible to hub through the shared BAS data mount. Hub also tails recording lifecycle events from that journal. Hub waits for analytics JSON, merges its own intent/ack journal, then writes a local export and uploads the merged behavior JSON to S3. BAS analytics is an independent worker; its :8993 HTTP endpoints expose worker status, not a live BAS-to-hub stream.',10,MUTED)

flow_card(40,501,cw,252,'A5','Retrieval / archive browser','Retrieval API (S :8001)','Archive browser (C)',[
 ('right',True,['samples[].target_reward_site, stimulus_recommendation, reward_recommendation'],
  'HTTP GET /api/v1/experiments/{id}/annotations - frame-linked results'),
 ('left',False,['experiment_id, recording_id, time range, kinds, format, overlay flags'],
  'Catalog / playback reads; POST /exports and /catalog/sync')],
 'Browser opens signed S3 video URLs directly (generic GET / Range); local video is served by API. Saved behavior is optional: video/keypoint access works without it. Red describes annotation payloads, not every retrieval endpoint.', '[S8] app.py, recorder/annotations.py and video_export.py')
box(60+cw,501,cw,252,PALE,RULE)
txt(78+cw,517,'Storage and configuration boundary',13,bold=True)
para(78+cw,549,cw-36,'<b>Shared protocol source:</b> hub reads abstract protocol JSON from S3 or HUB_PROTOCOL_ROOT. GUI asks hub; hub sends a pinned, hashed envelope directly to tracker, controller and BAS. Tracker does not fetch protocols. See page 6.<br/><br/><b>Reproducible archive:</b> arena.experiment_configuration preserves the full envelope. Legacy arena threshold fields can remain in saved evidence; they are not the current live wire contract. MP4/JPEG, Parquet, catalog IDs, hashes, signing and export status remain generic storage data.<br/><br/><b>No live retrieval dependency:</b> retrieval uses local files or S3, with no live experiment-service socket. Tracker still uses S3 for archive publication independently of hub protocol loading.',10.2,MUTED)
footer('Sources: [S1], [S5], [S8], [S9]. Hub uploads merged behavior JSON; tracker publishes video/keypoints/manifests. Both meet through storage.')

# ----------------------------------------------------------------------- 5
header('Roles, interpretation and source index',
       'Use the edge IDs on pages 1-4 to locate the exact transport, sender/receiver direction and fields. Ports are code/Compose defaults; deployment overrides may differ.')

rows=[
 ('Video server','8000','Hub; controller; GUI; native panel','S3 archive object store (not protocols)'),
 ('Controller','8002 (WS / + HTTP)','Hub config; BAS; GUI; diagnostics','Video server WS /control + HTTP status'),
 ('GUI web','8003 native / 8000 container','Live / Hardware operator browsers','Video server; controller; hub HTTP APIs'),
 ('behavior_analyser (BAS)','8994','Hub bridge/config; optional BAS browser','Controller WS /'),
 ('BAS analytics worker','8993','Optional worker health/status clients','Shared journal/files (no upstream service RPC)'),
 ('control_hub','8980','Resources; GUI coordination; hub dashboard','Tracker/controller/BAS; resources; S3'),
 ('Sound resource','8971','Hub commands/probes','Hub registration; local audio backend'),
 ('Feeder resources','8972 per container','Hub commands/probes','Hub registration; physical feeder HTTP API'),
 ('Retrieval API','8001','Archive browsers; export/API clients','Local archive/catalog; S3; no live experiment service'),
]
x=[40,248,435,738]; widths=[208,187,303,412]
box(40,137,1110,272,white,RULE)
C.setFillColor(PALE);C.rect(40,H-137-30,1110,30,fill=1,stroke=0)
for xx,title in zip(x,['Service','Listens as server (S)','Clients accepted','Acts as client (C) / storage consumer']): txt(xx+10,146,title,10,bold=True)
for i,row in enumerate(rows):
    yy=169+i*26
    if i%2==1:
        C.setFillColor(HexColor('#F7F9FB'));C.rect(41,H-yy-24,1108,26,fill=1,stroke=0)
    for xx,ww,value in zip(x,widths,row): para(xx+10,yy+3,ww-18,html.escape(value),8.8)

para(40,427,538,'<b>Color rule:</b> red marks specific scientific judgments, fixed experiment fields and sound-policy metadata. Generic reward-site fields, reward pools and boolean reward controls are blue in diagrams and normal text in JSON. A protocol instance ID such as "feeder_2" stays generic wherever it is carried; its spelling does not imply feeder-specific coupling. Mixed messages are colored field by field. Red arrows indicate that some scientific content is present, not that every reward field is specific.<br/><br/><b>Current topology:</b> hub directly configures tracker, controller and BAS, activates tracker readiness and starts recording. GUI has no BAS data subscription or resource-command socket. BAS has no direct hardware socket. Native panel and direct BAS/hub dashboards remain optional clients.',10,MUTED)
para(610,427,540,'<b>Current versus proposed:</b> this includes working-tree changes. Protocol ownership, direct configuration delivery and revision gates are implemented. Per-frame frame_analysis, set_analysis_context and generic BAS intent/result exchange remain proposals. Controller still aggregates windows. GUI implements local/remote selection, hub history, Hardware gateway and bounded hub WS relay. JSON specifications start at page 7.<br/><br/><b>Execution caveats:</b> the bridge may actuate during live_preview as well as running. An acknowledgement reports the adapter result, not independently measured delivery. volume_ul=50 is bridge metadata; the feeder uses timed motor movement. Preparation can partially distribute; readiness gates recording rather than providing distributed rollback.',10,MUTED)

txt(40,608,'SOURCE INDEX',10,BLUE,bold=True)
txt(40,629,'V = C:/Users/User/Documents/MSU/Projects/videoserver_mwe',9,MUTED)
txt(40,644,'E = C:/Users/User/Documents/MSU/Projects/msu-neuro-experiment-server',9,MUTED)
sources=[
 ('S1','V/server/{routes_ws,routes_http,static_points,protocol_state,capture_loop}.py; V/recorder/manifest.py'),
 ('S2','V/clients/{controller,controller_api,judge}.py'),
 ('S3','E/services/gui_web/README.md; app/gui_app/{main,upstream,heading,relay,services}.py'),
 ('S4','E/services/control_hub/app/{main,bas_bridge,router,registry,models,service_probe}.py; docker-compose.yaml'),
 ('S5','E/services/state_server_behavior_analyzer/app/{main,environment,controller_link/*,analytics/worker,analytics_main}.py'),
 ('S6','E/services/resource_sound_stimulus/app/{main,hub_register,tone_player}.py'),
 ('S7','E/services/resource_syringe_feeder/app/{main,hub_register,feeder_client}.py'),
 ('S8','V/data_retrieval_api/{app.py,Dockerfile}; V/recorder/{annotations,retrieval,export,video_export}.py; docker-compose.yaml'),
 ('S9','E/services/control_hub/app/archive/{coordinator,assembler,uploader}.py; V/services_scalability.md; gui_hub_integration.md'),
 ('S10','E/services/control_hub/app/{experiment_protocols,experiment_coordinator,experiment_config}.py; V/server/experiment_state.py'),
]
for i,(code,path) in enumerate(sources):
    yy=665+i*12.3
    txt(40,yy,code,8.1,BLUE,bold=True);txt(69,yy,path,8.1,MUTED)
footer('Inspected 2026-10-16 working trees in V and E. This reference documents source contracts, not a live deployment compatibility check.')

# ----------------------------------------------------------------------- 6
header('Protocol selection, direct delivery and readiness',
       'The hub owns protocol loading. The same immutable, hashed configuration goes directly to each consumer; live observations do not select an experiment.')
node(40,155,245,'GUI web','Separate service, local or remote\nProtocol / identity / start adapters',h=80)
node(450,155,280,'control_hub :8980','ProtocolStore + ExperimentCoordinator\nPersisted configuration and provenance',h=80)
node(900,155,250,'S3 or local protocol root','experiment_data/<arena>/<protocol>/\nprotocol_metadata.json',h=80)
arrow([(285,195),(450,195)],both=True)
caption(368,251,['Catalog / lookup / selection','GUI HTTP -> hub /v1/*'],red=False)
arrow([(730,195),(900,195)],both=True)
caption(816,251,['Load once on selection','Prepare/start reuse pinned JSON'],red=False)
arrow([(590,235),(590,335),(187,335),(187,405)])
arrow([(590,335),(590,405)])
arrow([(590,335),(1007,335),(1007,405)])
caption(187,348,['1. PUT /experiment/configuration','Adopt identity + snapshot; disarm'],red=False)
caption(590,348,['2. WS configure_experiment','Require acknowledgement + revision'],red=False)
caption(1007,348,['3. PUT /experiment/configuration','Require matching revision'],red=False)
node(40,405,295,'Tracker :8000','Measured source / geometry owner\nPublishes thresholds, zones and revision',h=85)
node(442,405,295,'Controller :8002','Directly installed configuration\nHeading v12; existing windowed judge',h=85)
node(860,405,290,'BAS :8994','Directly installed configuration\nAccept only matching heading revisions',h=85)
arrow([(335,455),(442,455)])
caption(389,509,['/control','Normalized zones'],red=False)
arrow([(737,455),(860,455)],red=True)
caption(799,509,['heading v12','Pixel zones + verdicts'])
box(40,566,1110,188,PALE,RULE)
para(58,580,1074,'<b>4. Activate:</b> hub POSTs tracker /experiment/activate with config_revision. Tracker verifies geometry, source, scale and camera requirements before ready=true. Hub reports ready only after consumer acknowledgement and tracker activation.<br/><br/><b>Recording start:</b> GUI -> hub /v1/experiment/recording/start. Hub prepares again using the measured scene and pinned protocol, checks revisions, then POSTs tracker /recording/start with config_revision. Recording stop remains GUI -> tracker /recording/stop.<br/><br/><b>Edits and restart:</b> geometry/source changes disarm tracker. GUI geometry edits request hub preparation. Recovery can restore the pinned revision to an unconfigured controller/BAS; changed tracker state or conflicting revisions require preparation. After tracker adoption, failed distribution leaves recording disarmed.',11,MUTED)
footer('Sources: [S1], [S2], [S3], [S5], [S10]. Full envelope, hashes, API examples and recovery details follow in the JSON reference.')

appendix.render({**globals(), 'page_number':page_number}, PLANNED)
C.save()
print('Pages:', page_no, 'JSON examples:', len(appendix.EXAMPLES))
print(OUT)
