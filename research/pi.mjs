import {Agent} from "@earendil-works/pi-agent-core";
import {streamSimple} from "@earendil-works/pi-ai/api/openai-completions";
import {createInterface} from "node:readline";

for await (const line of createInterface({input: process.stdin})) {
  try {
    const {id,baseUrl,messages,maxTokens}=JSON.parse(line);
    const model={api:"openai-completions",provider:"local",baseUrl,id,name:id,
      reasoning:false,input:["text"],contextWindow:4096,maxTokens:256,
      cost:{input:0,output:0,cacheRead:0,cacheWrite:0},
      compat:{supportsDeveloperRole:false,supportsStore:false,maxTokensField:"max_tokens"}};
    const agent=new Agent({
      initialState:{model,systemPrompt:messages[0].content,tools:[],thinkingLevel:"off",
        messages:messages.slice(1,-1).map(m=>({...m,timestamp:Date.now()}))},
      streamFn:(m,c,o)=>streamSimple(m,c,{...o,apiKey:"local",temperature:0,maxTokens,maxRetries:0}),
    });
    await agent.prompt(messages.at(-1).content);
    const msg=agent.state.messages.at(-1);
    if (msg.role!=="assistant" || msg.errorMessage) throw Error(msg.errorMessage||"Pi failed");
    console.log(JSON.stringify([msg.content.map(p=>p.text??"").join(""),msg.usage.input+msg.usage.cacheRead,msg.usage.output]));
  } catch(error) { console.log(JSON.stringify({error:String(error)})); }
}
