classdef Calculator < handle
    properties
        LastResult double = 0
    end

    methods
        function obj = Calculator()
            obj.LastResult = 0;
        end

        function result = add(obj, a, b)
            result = a + b;
            obj.updateState(result);
        end

        function result = squared(obj, value)
            result = Calculator.power(value, 2);
            obj.updateState(result);
        end
    end

    methods (Access = private)
        function updateState(obj, result)
            obj.LastResult = result;
        end
    end

    methods (Static)
        function result = power(base, exponent)
            result = base ^ exponent;
        end
    end
end
