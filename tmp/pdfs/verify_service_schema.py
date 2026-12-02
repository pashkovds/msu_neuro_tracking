from pathlib import Path
from PIL import Image, ImageDraw
from pypdf import PdfReader
import pdfplumber
import ast
import json
import re
import typing
import pydantic
import service_json_appendix as a
import current_protocol_contracts
import pypdfium2 as pdfium
import importlib.util

current_protocol_contracts.update(a)

root=Path(__file__).resolve().parents[2]
pdf=root/'output/pdf/experiment_service_connections.pdf'
r=PdfReader(pdf)
assert len(r.pages)>=44
alltext='\n'.join(p.extract_text() for p in r.pages)
for i, page in enumerate(r.pages, 1):
    assert f'{i} / {len(r.pages)}' in page.extract_text()
assert 'experiment_data/<arena>/<protocol>/' in alltext
for needle in ('Video server','Controller','GUI','behavior_analyser','control_hub','Sound','Feeder','Retrieval','/v1/identity-history','/hub-api/v1/intent','target_reward_site','reward_recommendation','reward_site','Exact typed field dictionary','/experiment/activate','/v1/experiment/identity','/v1/experiment/prepare','configure_experiment_result','protocol_hash','source_context','Heading v=12','features.hub_events=true'):
    assert needle in alltext,needle
for obsolete in ('target_feeder', 'at_feeder', 'feeder_slot', 'AT FEEDER', 'AT_FEEDER_ZONE', 'last_feed_feeder', 'feeder_pool', 'hub_events=false', 'hub-to-tracker control path was found', 'tracker reads abstract protocol JSON', 'v=11 in current code', 'heading:11', 'Names are reserved feeder_1'):
    assert obsolete not in alltext, obsolete
bad=[]
with pdfplumber.open(pdf) as doc:
    for i,p in enumerate(doc.pages,1):
        for w in p.extract_words(extra_attrs=['non_stroking_color']):
            # Reward IDs, pools and binary controls must never inherit red
            # from adjacent scientific metadata on a compact JSON line.
            generic = re.search(r'(?:target_reward_site|at_reward_site|at_target_reward_frames|at_target_reward_site_ratio|reward_recommendation|reward_pool|last_reward_site|reward_site_env|provide_reward|feeder_\d+)', w['text'])
            color = w['non_stroking_color']
            if generic and isinstance(color, (tuple, list)) and len(color) == 3:
                assert not (color[0] > .6 and color[1] < .3 and color[2] < .4), (i, w['text'], color)
            if w['x0']<20 or w['x1']>p.width-20 or w['top']<20 or w['bottom']>p.height-20:
                bad.append((i,w['text'],round(w['x0'],1),round(w['x1'],1),round(w['top'],1)))
assert not bad,bad[:20]
for example in a.EXAMPLES:
    assert json.loads('\n'.join(a.compact(example)))==example

def models(path):
    tree=ast.parse(path.read_text(encoding='utf-8-sig'))
    scope={**vars(typing),'BaseModel':pydantic.BaseModel,'Field':pydantic.Field,'ConfigDict':pydantic.ConfigDict,'__name__':'document_type_check'}
    known={'BaseModel'}
    for cls in [n for n in ast.walk(tree) if isinstance(n,ast.ClassDef)]:
        if not any(ast.unparse(x) in known for x in cls.bases): continue
        node=ast.ClassDef(name=cls.name,bases=cls.bases,keywords=[],body=[n for n in cls.body if isinstance(n,(ast.AnnAssign,ast.Assign))],decorator_list=[])
        module=ast.fix_missing_locations(ast.Module(body=[node],type_ignores=[]))
        exec(compile(module,str(path),'exec'),scope)
        known.add(cls.name)
    return scope

# Compile field declarations only: no application imports, startup hooks, I/O or commands.
m=models(a.V/'server/routes_http.py')
m['SourceConfig'].model_validate(next(x for x in a.EXAMPLES if isinstance(x,dict) and 'upload_to_s3' in x and 'yolo_conf' in x))
m['Identity'].model_validate(a.IDS)
m['StaticKeypoints'].model_validate({'points':a.POINTS,'pixels_per_cm':9.6})
m=models(a.V/'data_retrieval_api/app.py')
m['ExportRequest'].model_validate(a.exportreq)
m=models(a.E/'services/state_server_behavior_analyzer/app/environment.py')
m['State'].model_validate(a.basstate)
m=models(a.E/'services/state_server_behavior_analyzer/app/controller_link/models.py')
m['HeadingWindow'].model_validate(a.heading)
assert a.heading['target_reward_site'] == 'feeder_2'
assert a.heading['at_reward_site'] == 'feeder_3'
assert a.command['params']['bas_trigger']['provide_reward'] is True
assert a.command['params']['bas_trigger']['reward_reason'] == 'at_target_reward_site'
assert a.intent['selector'] == {'reward_site': 'feeder_2'}
a.CONFIG_MODEL.validate(a.CONFIGURATION, require_geometry=True)
for index, path in enumerate((a.V/'shared/experiment_config.py', a.E/'services/state_server_behavior_analyzer/app/experiment_config.py')):
    spec=importlib.util.spec_from_file_location(f'pdf_consumer_config_{index}', path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.validate(a.CONFIGURATION, require_geometry=True)
assert a.pose['config_revision']==a.heading['config_revision']==a.basstate['config_revision']==a.CONFIGURATION['config_revision']
assert all(z['coordinate_space']=='normalized_image' for z in a.pose['zones'])
assert all(z['coordinate_space']=='source_pixels' for z in a.heading['zones'])
assert not {'static_keypoints','feeder_radius_px','delta_angle','wall_margin_px','arena_circle'} & a.pose.keys()
assert not {'delta_angle','wall_margin_px','arena_circle','feeders'} & a.heading.keys()
m=models(a.E/'services/control_hub/app/models.py')
for v in (a.soundreg,a.feedreg):m['ServiceRegistration'].model_validate(v)
m['IntentRequest'].model_validate(a.intent)
m['RunEvent'].model_validate(a.event)
m=models(a.E/'services/resource_syringe_feeder/app/main.py')
m['CommandBody'].model_validate(a.command)
render_dir=root/'tmp/pdfs/current20261016'
render_dir.mkdir(exist_ok=True)
rendered=pdfium.PdfDocument(str(pdf))
images=[]
for i in range(len(rendered)):
    page=rendered[i]
    bitmap=page.render(scale=1.25)
    path=render_dir/f'page-{i+1:02}.png'
    bitmap.to_pil().save(path)
    bitmap.close()
    page.close()
    images.append(path)
rendered.close()
assert len(images)==len(r.pages)
for group in range(0,len(images),6):
    sheet=Image.new('RGB',(1600,1755),'#dce4ea')
    draw=ImageDraw.Draw(sheet)
    for j,path in enumerate(images[group:group+6]):
        im=Image.open(path).convert('RGB')
        im.thumbnail((790,550))
        x=(j%2)*800+(800-im.width)//2
        y=(j//2)*585+25
        sheet.paste(im,(x,y))
        draw.text(((j%2)*800+10,(j//2)*585+6),'Page '+str(group+j+1),fill='black')
    sheet.save(render_dir/f'contact-{group//6+1}.png')
print('Verified',len(r.pages),'pages;',len(a.EXAMPLES),'JSON blocks round-trip; source model, configuration/hash and coordinate checks passed; no out-of-page text;', (len(images)+5)//6,'contact sheets rendered.')
print('Page titles:')
for i,p in enumerate(r.pages,1):
    print(i, p.extract_text().splitlines()[1])
