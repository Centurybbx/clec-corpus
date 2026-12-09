use std::{env,io::{self,BufWriter,Write}};
use tantivy::{Index, TantivyDocument, schema::{Value}};
use serde_json::{json,Value as J};
fn main()->Result<(),Box<dyn std::error::Error>>{
 let path=env::args().nth(1).expect("index directory");
 let idx=Index::open_in_dir(path)?;
 let schema=idx.schema();
 let reader=idx.reader()?;
 let searcher=reader.searcher();
 let out=io::stdout();let mut writer=BufWriter::new(out.lock());
 for (segment_ord,segment) in searcher.segment_readers().iter().enumerate(){
  for doc_id in segment.doc_ids_alive(){
   let doc:TantivyDocument=searcher.doc(tantivy::DocAddress::new(segment_ord as u32,doc_id))?;
   let field=|name|schema.get_field(name).unwrap();
   let st=|name|doc.get_first(field(name)).and_then(|v|v.as_str()).unwrap_or("");
   let n=|name|doc.get_first(field(name)).and_then(|v|v.as_u64()).filter(|v|*v!=u64::MAX);
   let date=doc.get_first(field("date")).and_then(|v|v.as_i64()).filter(|v|*v!=0).map(|d| format!("{:04}-{:02}-{:02}",d/10000,d/100%100,d%100));
   let kinds:Vec<_>=doc.get_all(field("other_kinds")).filter_map(|v|v.as_str()).collect();
   if n("snippet_only")==Some(1){return Err("unexpected snippet-only row: needs separate handling".into())}
   let row: J=json!({"doc_id":st("doc_id"),"work_id":st("work_id"),"source_id":st("source_id"),"ordinal":n("ordinal"),"kind":st("kind"),"quality":n("quality"),"date":date,"start_sec":n("start_sec"),"end_sec":n("end_sec"),"title":st("title"),"heading":st("heading"),"body":st("body"),"origin_url":st("origin_url"),"other_kinds":kinds,"license_mode":"full"});
   serde_json::to_writer(&mut writer,&row)?;writer.write_all(b"\n")?;
  }
 }
 writer.flush()?; Ok(())
}
