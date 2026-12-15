function(doc) {
    if (doc.type == 'task' && (doc.state == 'done' || doc.state == 'error'))  {
        emit(doc._id, doc._rev);
    }
}
