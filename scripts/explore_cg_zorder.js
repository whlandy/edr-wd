ObjC.import('CoreGraphics');
var wins = $.CGWindowListCopyWindowInfo($.kCGWindowListOptionOnScreenOnly, $.kCGNullWindowID);
var n = wins.count;
var out = [];
for (var i = 0; i < n; i++) {
  var w = wins.objectAtIndex(i);
  var owner = ObjC.unwrap(w.objectForKey('kCGWindowOwnerName')) || '';
  var name = ObjC.unwrap(w.objectForKey('kCGWindowName')) || '';
  var num = ObjC.unwrap(w.objectForKey('kCGWindowNumber'));
  var pid = ObjC.unwrap(w.objectForKey('kCGWindowOwnerPID'));
  var layer = ObjC.unwrap(w.objectForKey('kCGWindowLayer'));
  var b = ObjC.deepUnwrap(w.objectForKey('kCGWindowBounds')) || {};
  out.push([i, owner, pid, num, layer, name, Math.round(b.X||0)+','+Math.round(b.Y||0)+','+Math.round(b.Width||0)+'x'+Math.round(b.Height||0)].join('\t'));
}
out.join('\n');
