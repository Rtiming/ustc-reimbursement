"""Funding warning continuation is typed and scoped through the real MCP surface."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parents[1]


class FundingConfirmationMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_confirmation_schema_and_original_job_dispatch(self):
        with tempfile.TemporaryDirectory() as temp:
            server = Path(temp)/'capture.py'
            server.write_text('import sys\nsys.path.insert(0,'+repr(str(ROOT/'tools'))+')\n'
                'from reimbursement_mcp import create_server\n'
                'class Capture:\n'
                ' def enqueue(self,*args):return {"ok":True,"args":args}\n'
                'create_server(Capture()).run(transport="stdio")\n')
            parameters = StdioServerParameters(command=sys.executable, args=[str(server)], cwd=temp)
            async with Client(parameters, read_timeout_seconds=20) as client:
                tool = next(t for t in (await client.list_tools()).tools if t.name=='reimbursement_stage')
                catalog = json.loads((ROOT/'mcp/tool_catalog.json').read_text())
                advertised = next(t for t in catalog['tools'] if t['name']==tool.name)
                self.assertEqual(advertised['inputSchema'], tool.input_schema)
                self.assertIn('warning_job_id', tool.input_schema['properties'])
                option = await client.call_tool(tool.name, {'case_id':'fixture','stage':'options',
                                                            'request_id':'options-preview','tab_id':'99'})
                self.assertFalse(option.is_error)
                self.assertEqual(option.structured_content['args'][2],
                                 {'stage':'options','tab_id':'99','noop_only':False})
                self.assertFalse(option.structured_content['args'][-1])
                args = {'case_id':'fixture','stage':'funding','request_id':'original-warning-confirm',
                        'execute':True,'tab_id':'99','warning_job_id':'j_'+'a'*24}
                result = await client.call_tool(tool.name,args)
                self.assertFalse(result.is_error)
                self.assertEqual(result.structured_content['args'][2],
                    {'stage':'funding','tab_id':'99','warning_job_id':'j_'+'a'*24})
                self.assertTrue(result.structured_content['args'][-1])
                rejected = await client.call_tool(tool.name,{**args,'stage':'basic'})
                self.assertTrue(rejected.is_error or rejected.structured_content.get('ok')is False)


if __name__=='__main__':
    unittest.main()
