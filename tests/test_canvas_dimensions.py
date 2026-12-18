import importlib.util
import json
import math
import os
from pathlib import Path
import sys
import unittest

source=Path(os.environ.get('MEDIA_SOURCE',str(Path(__file__).resolve().parents[1]/'src/doubao_media_proxy.py')))
sys.path.insert(0,str(source.parent))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
spec=importlib.util.spec_from_file_location('canvas_dimensions',source)
media=importlib.util.module_from_spec(spec);sys.modules[spec.name]=media;spec.loader.exec_module(media)

class CanvasDimensions(unittest.TestCase):
    def canvas(self,kind,width,height):
        client=object.__new__(media.DoubaoClient)
        requests=[]
        def post(path,body):
            requests.append((path,body))
            if path.endswith('/get_by_asset'):return {'code':0,'data':{'canvas_workspace_id':'canvas'}}
            if path.endswith('/actions'):
                item=body['req']['actions'][0]['target_item']
                for key in ('width','height'):
                    value=item['transform'][key]
                    if type(value) not in (int,float) or not math.isfinite(value) or value<=0:
                        raise media.DoubaoError('json: cannot unmarshal string into Go struct field CanvasWorkspaceTransform.req.actions.target_item.transform.'+key+' of type float64')
                return {'code':0}
            ready=any(p.endswith('/actions') for p,_ in requests)
            info=({'video_model':{'video_list':{'main':{'main_url':'https://example.test/video?lr=unwatermarked','vwidth':720,'vheight':1280}}}} if kind=='video' else {'image_ori_raw':{'url':'https://example.test/raw.png'}})
            items={'item':{'asset':{'asset_key':'asset',kind+'_info':info}}} if ready else {}
            return {'code':0,'data':{'snapshot':{'version':'1','doc':{'items':items}}}}
        client._post_json=post
        result=client._canvas_original_asset('conversation',{'key':'asset','kind':kind,'info':{'width':width,'height':height}})
        wire=next(b['req']['actions'][0]['target_item'] for p,b in requests if p.endswith('/actions'))
        return result,wire

    def test_video_dimensions_as_strings_can_initialize_unopened_canvas(self):
        _,wire=self.canvas('video','720','1280')
        self.assertEqual(wire['transform']['width'],720)
        self.assertEqual(wire['transform']['height'],1280)
        self.assertEqual(wire['asset']['meta']['natural_width'],720)
        self.assertEqual(wire['asset']['meta']['natural_height'],1280)
        self.assertEqual(json.loads(json.dumps(wire))['transform']['width'],720)

    def test_image_dimensions_as_strings_can_initialize_unopened_canvas(self):
        _,wire=self.canvas('image','2048','2048')
        self.assertEqual(wire['transform']['width'],2048)
        self.assertEqual(wire['transform']['height'],2048)

    def test_numeric_and_decimal_dimensions_stay_numeric(self):
        for width,height in ((720,1280),('720.0','1280.0')):
            with self.subTest(width=width):
                _,wire=self.canvas('video',width,height)
                self.assertEqual(wire['transform']['width'],720)
                self.assertEqual(wire['transform']['height'],1280)

    def test_invalid_dimensions_use_positive_finite_defaults(self):
        for value in (None,'bad','NaN','Infinity',-10,0,True):
            with self.subTest(value=value):
                _,wire=self.canvas('video',value,value)
                self.assertEqual(wire['transform']['width'],1024)
                self.assertEqual(wire['transform']['height'],1024)

if __name__=='__main__':unittest.main(verbosity=2)
