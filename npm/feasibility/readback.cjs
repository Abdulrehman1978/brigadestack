'use strict';
// Waits between registry read-backs. npm can take several minutes to show a version it just accepted.
function readbackDelays(totalMs=600000,firstMs=15000,capMs=60000) {
  const delays=[0];
  let spent=0,next=firstMs;
  while(spent<totalMs) {
    const delay=Math.min(next,totalMs-spent);
    delays.push(delay);spent+=delay;next=Math.min(next*2,capMs);
  }
  return delays;
}
const registrySemver=/^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-(?:0|[1-9]\d*|\d*[a-zA-Z-][\da-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][\da-zA-Z-]*))*)?(?:\+[\da-zA-Z-]+(?:\.[\da-zA-Z-]+)*)?$/;
// Check the package's tags independently of the missing exact version. An
// explicit tags object with no latest is valid for a bootstrapped package.
function requireLatestAdvance(npm,name,version) {
  const result=npm(['view',name,'dist-tags','--json']);
  const tags=result.json;
  if(result.status!==0 || !tags || typeof tags!=='object' || Array.isArray(tags) ||
      !Object.values(tags).every(value=>typeof value==='string' && registrySemver.test(value))) {
    throw new Error(`Cannot establish current latest tag for ${name}`);
  }
  if(!Object.hasOwn(tags,'latest')) return;
  const latest=tags.latest.split('+')[0];
  const [core,prerelease]=latest.split('-',2);
  const target=version.split('.').map(BigInt);
  const current=core.split('.').map(BigInt);
  const precedence=target.findIndex((value,index)=>value!==current[index]);
  if(precedence===-1 ? prerelease===undefined : target[precedence]<current[precedence]) {
    throw new Error(`Refusing to publish ${name}@${version}: latest is already ${tags.latest}`);
  }
}
module.exports={readbackDelays,registrySemver,requireLatestAdvance};
