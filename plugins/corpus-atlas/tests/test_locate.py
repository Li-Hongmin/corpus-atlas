def test_locate_pages():
    from corpus_atlas.locate import hits
    assert list(hits('none\fﬁbro-\nnectin  study\f', 'fibronectin study')) == [2]
    assert list(hits('a\fb','a b')) == []
